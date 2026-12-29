"""ACP v1 protocol parsing, notification dispatch, and permission evaluation helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nulz.agent.engine import (
    EngineConfig,
    EngineTurnCallbacks,
    EngineTurnRequest,
    McpServerEndpoint,
    is_tool_allowed_by_policy,
    parse_tool_permission_request,
)
from nulz.agent.types import ContextUsage, ModelOption, ModelParameterSpec

if TYPE_CHECKING:
    from collections.abc import Sequence


def _build_acp_mcp_servers(
    mcp_servers: tuple[McpServerEndpoint, ...],
) -> list[dict[str, Any]]:
    return [
        {
            "name": ep.name,
            "type": "http",
            "url": ep.url,
            "headers": [{"name": "Authorization", "value": f"Bearer {ep.bearer_token}"}],
        }
        for ep in mcp_servers
    ]


def _flatten_acp_option_values(raw_vals: object) -> list[dict[str, Any]]:
    if not isinstance(raw_vals, list):
        return []
    flat_vals: list[dict[str, Any]] = []
    for item in raw_vals:
        if isinstance(item, dict) and isinstance(item.get("options"), list):
            flat_vals.extend(v for v in item["options"] if isinstance(v, dict))
        elif isinstance(item, dict):
            flat_vals.append(item)
        elif isinstance(item, str):
            flat_vals.append({"value": item, "name": item})
    return flat_vals


def _extract_option_values(flat_vals: list[dict[str, Any]]) -> list[str]:
    return [
        str(v.get("value") or v.get("id") or "") for v in flat_vals if v.get("value") or v.get("id")
    ]


def _parse_acp_config_options(
    config_options: object,
    *,
    supports_images: bool = False,
) -> tuple[list[ModelOption], str]:
    """Parse ACP v1 ``configOptions`` into ModelOption items with effort/parameters."""
    if not isinstance(config_options, list):
        return [], ""
    model_entries: list[dict[str, Any]] = []
    default_model = ""
    efforts: list[str] = []
    default_effort = ""
    extra_params: list[ModelParameterSpec] = []
    effort_ids = {"thought_level", "reasoning_effort", "effort"}

    for opt in config_options:
        if not isinstance(opt, dict):
            continue
        opt_id = str(opt.get("id") or "").strip()
        opt_cat = str(opt.get("category") or opt_id).strip().lower()
        cur_val = str(opt.get("currentValue") or opt.get("default") or "").strip()
        flat_vals = _flatten_acp_option_values(opt.get("options") or opt.get("values") or [])

        if opt_cat == "model" or opt_id == "model":
            model_entries = flat_vals
            default_model = cur_val or default_model
        elif opt_cat in effort_ids or opt_id in effort_ids:
            efforts = _extract_option_values(flat_vals)
            default_effort = cur_val or (efforts[0] if efforts else "")
            if efforts:
                extra_params.append(
                    ModelParameterSpec(
                        id=opt_id or "thought_level",
                        name=str(opt.get("name") or "Effort"),
                        values=tuple(efforts),
                        default=default_effort,
                    )
                )
        elif flat_vals and opt_id:
            vals = tuple(_extract_option_values(flat_vals))
            if vals:
                extra_params.append(
                    ModelParameterSpec(
                        id=opt_id,
                        name=str(opt.get("name") or opt_id),
                        values=vals,
                        default=cur_val or vals[0],
                    )
                )

    models = _build_model_options(
        model_entries,
        efforts=efforts,
        default_effort=default_effort,
        extra_params=extra_params,
        supports_images=supports_images,
    )
    if not default_model and models:
        default_model = models[0].id
    return models, default_model


def _build_model_options(
    model_entries: Sequence[dict[str, Any]],
    *,
    efforts: list[str],
    default_effort: str,
    extra_params: list[ModelParameterSpec],
    supports_images: bool,
) -> list[ModelOption]:
    models: list[ModelOption] = []
    for entry in model_entries:
        mid = str(entry.get("value") or entry.get("id") or "").strip()
        if not mid:
            continue
        name = str(entry.get("name") or entry.get("displayName") or mid)
        ctx = entry.get("contextWindow") or entry.get("context_window")
        models.append(
            ModelOption(
                id=mid,
                name=name,
                context_window=int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None,
                efforts=tuple(efforts),
                default_effort=default_effort,
                supports_images=supports_images,
                parameters=tuple(extra_params),
            )
        )
    return models


def _extract_acp_usage(params: dict[str, Any], source: str) -> ContextUsage | None:
    raw_update = params.get("update")
    update: dict[str, Any] = raw_update if isinstance(raw_update, dict) else params
    used = update.get("used", update.get("usedTokens", update.get("totalTokens")))
    size = update.get(
        "size",
        update.get("contextWindow", update.get("windowTokens", update.get("maxTokens"))),
    )
    if used is None and size is None:
        return None
    return ContextUsage(
        used_tokens=int(used or 0),
        window_tokens=int(size or 0),
        input_tokens=int(update.get("inputTokens", 0) or 0),
        output_tokens=int(update.get("outputTokens", 0) or 0),
        cached_tokens=int(update.get("cachedTokens", 0) or 0),
        source=source,
    )


@dataclass
class AcpTurnBuffer:
    """Mutable accumulator for streamed ACP notification updates during one turn."""

    engine_name: str
    callbacks: EngineTurnCallbacks
    text_parts: list[str]
    thinking_parts: list[str]
    usage_box: list[ContextUsage]
    prompt_active: bool = False

    def handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        raw_update = params.get("update")
        update: dict[str, Any] = raw_update if isinstance(raw_update, dict) else params
        kind = str(update.get("sessionUpdate") or update.get("type") or "")
        if kind == "usage_update":
            parsed = _extract_acp_usage(update, source=f"{self.engine_name}_acp")
            if parsed is not None:
                self.usage_box.append(parsed)
                self.callbacks.on_context_usage(parsed)
            return
        if not self.prompt_active:
            return
        content = update.get("content")
        chunk_text = ""
        if isinstance(content, dict) and content.get("type") == "text":
            chunk_text = str(content.get("text") or "")
        else:
            raw_text = update.get("text")
            if isinstance(raw_text, str):
                chunk_text = raw_text

        if kind in {"agent_message_chunk", "message_chunk"} and chunk_text:
            self.text_parts.append(chunk_text)
            self.callbacks.on_text_delta(chunk_text)
        elif kind in {"agent_thought_chunk", "thought_chunk"} and chunk_text:
            self.thinking_parts.append(chunk_text)
            self.callbacks.on_thinking_delta(chunk_text)
        elif kind in {"tool_call", "tool_call_update"}:
            self.callbacks.on_tool_note(dict(update))


def _pick_first_str(sources: tuple[dict[str, Any], ...], *keys: str) -> str:
    for src in sources:
        for key in keys:
            val: object = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _select_permission_option_id(options: list[Any], *, allowed: bool) -> Any:  # noqa: ANN401
    if allowed:
        for opt in options:
            if isinstance(opt, dict) and str(opt.get("kind") or "").lower() == "allow_once":
                return opt.get("optionId")
    for opt in options:
        if not isinstance(opt, dict):
            continue
        okind = str(opt.get("kind") or "").lower()
        if allowed and "allow" in okind:
            return opt.get("optionId")
        if not allowed and ("reject" in okind or "deny" in okind):
            return opt.get("optionId")
    return None


def _evaluate_acp_permission(
    params: dict[str, Any],
    config: EngineConfig,
    request: EngineTurnRequest,
) -> bool:
    raw_tc = params.get("toolCall")
    tool_call: dict[str, Any] = raw_tc if isinstance(raw_tc, dict) else {}
    raw_meta = tool_call.get("_meta")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    sources = (tool_call, meta, params)

    candidates: list[str] = []
    for src in sources:
        for key in (
            "name",
            "toolName",
            "tool_name",
            "serverName",
            "server",
            "title",
            "tool",
            "kind",
            "toolCallId",
        ):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())

    mcp_servers_names = tuple(ep.name for ep in request.mcp_servers)
    allowed = any(
        is_tool_allowed_by_policy(
            cand,
            config.cli_tool_policy,
            read_only_turn=request.read_only,
            known_mcp_tools=request.known_mcp_tools,
            mcp_server_names=mcp_servers_names,
        )
        for cand in (candidates or [""])
    )
    if allowed or request.on_permission_request is None or request.read_only:
        return allowed

    raw_input = (
        tool_call.get("rawInput")
        if tool_call.get("rawInput") is not None
        else (
            tool_call.get("arguments")
            if tool_call.get("arguments") is not None
            else tool_call.get("input")
        )
    )
    perm_req = parse_tool_permission_request(
        tool_name=_pick_first_str(sources, "toolName", "tool_name", "name", "tool"),
        server_name=_pick_first_str(sources, "serverName", "mcpServer", "server"),
        kind=_pick_first_str(sources, "kind"),
        title=_pick_first_str(sources, "title"),
        raw_input=raw_input,
        known_mcp_tools=request.known_mcp_tools,
        mcp_server_names=mcp_servers_names,
        tool_call_id=_pick_first_str(sources, "toolCallId", "tool_call_id", "callId", "call_id"),
    )
    can_prompt = config.cli_tool_policy != "mcp_only" or (
        perm_req.is_mcp and config.mcp_scope == "inherit_harness"
    )
    if not can_prompt:
        return False
    decision = request.on_permission_request(perm_req)
    return bool(decision.allowed)


def handle_acp_server_request(
    method: str,
    params: dict[str, Any],
    config: EngineConfig,
    request: EngineTurnRequest,
) -> dict[str, Any]:
    if method != "session/request_permission":
        return {}
    allowed = _evaluate_acp_permission(params, config, request)
    raw_opts = params.get("options")
    options: list[Any] = raw_opts if isinstance(raw_opts, list) else []
    chosen_id = _select_permission_option_id(options, allowed=allowed)
    if chosen_id is not None:
        return {"outcome": {"outcome": "selected", "optionId": chosen_id}}
    return {
        "outcome": {
            "outcome": "selected" if allowed else "cancelled",
            "optionId": "allow_once" if allowed else "reject_once",
        }
    }
