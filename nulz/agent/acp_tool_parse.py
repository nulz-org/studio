"""Pure stateless normalization helpers for ACP v1 tool_call and tool_call_update payloads."""

from __future__ import annotations

import json
import re
from typing import Any

from nulz.agent.engine import (
    EXECUTE_TOOL_ALIASES,
    FILE_AND_EXEC_KINDS,
    NON_MCP_PATH_PREFIXES,
    sanitize_single_line,
)

MAX_TOOL_NAME_CHARS = 64
MAX_ARGUMENTS_PREVIEW_CHARS = 1200
MAX_RESULT_PREVIEW_CHARS = 1600
MAX_ERROR_CHARS = 600

_CANCELLED_STATUSES: frozenset[str] = frozenset({"cancelled", "canceled", "aborted"})
_READ_TOOL_ALIASES: frozenset[str] = frozenset(
    {"read_file", "view_file", "list_dir", "cat", "read_resource"}
)
_EDIT_TOOL_ALIASES: frozenset[str] = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "patch_file",
        "apply_patch",
    }
)
_SEARCH_TOOL_ALIASES: frozenset[str] = frozenset(
    {
        "grep_search",
        "search_web",
        "web_search",
        "find_by_name",
        "glob",
        "ripgrep",
        "grep",
        "codebase_search",
    }
)
_FETCH_TOOL_ALIASES: frozenset[str] = frozenset(
    {"fetch_url", "web_fetch", "search_web", "web_search", "read_url_content"}
)
_GENERIC_TOOL_TITLES: frozenset[str] = frozenset(
    {
        "read",
        "read file",
        "reading",
        "reading file",
        "view file",
        "edit",
        "edit file",
        "editing",
        "editing file",
        "write",
        "write file",
        "writing",
        "writing file",
        "create file",
        "delete",
        "delete file",
        "deleting",
        "deleting file",
        "move",
        "move file",
        "moving",
        "moving file",
        "run",
        "run command",
        "running",
        "running command",
        "execute",
        "executing",
        "execute command",
        "shell",
        "terminal",
        "command",
        "search",
        "searching",
        "search web",
        "web search",
        "grep",
        "grep search",
        "fetch",
        "fetching",
        "fetch url",
        "web fetch",
        "think",
        "thinking",
        "switch mode",
        "tool",
        "tool call",
    }
)
_KNOWN_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py", ".md", ".json", ".yaml", ".yml", ".toml", ".txt", ".csv", ".bin", ".rom",
        ".xml", ".ts", ".tsx", ".js", ".jsx", ".sh", ".log", ".png", ".jpg", ".jpeg",
        ".webp", ".html", ".css", ".c", ".cc", ".cpp", ".h", ".hpp", ".rs", ".go",
        ".sql", ".ini", ".cfg", ".lock",
    }
)  # fmt: skip

_MCP_DUNDER_RE = re.compile(r"^mcp__([^_][^/]*?)__(.+)$", flags=re.IGNORECASE)
_MCP_SLASH_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)$")
_MCP_COLON_RE = re.compile(
    r"^(?:mcp:)?([A-Za-z0-9][A-Za-z0-9._-]*):([A-Za-z0-9][A-Za-z0-9._-]*)$",
    flags=re.IGNORECASE,
)
_CALL_PREFIX_RE = re.compile(
    r"^(?:call|calling|invoke|invoking|run|running)\s+([A-Za-z0-9_.:/@-]+)$",
    flags=re.IGNORECASE,
)
_CLEAN_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_SIMPLE_KIND_MAP: dict[str, str] = {
    "delete": "delete_file",
    "move": "move_file",
    "think": "think",
    "switch_mode": "switch_mode",
}
_INPUT_DETAIL_KEYS: tuple[str, ...] = (
    "CommandLine",
    "command",
    "cmd",
    "query",
    "search_query",
    "Query",
    "Path",
    "path",
    "file_path",
    "filepath",
    "url",
    "URL",
    "pattern",
)
_TOOL_PREFIX_STRIP_MAP: dict[str, tuple[str, ...]] = {
    "read_file": ("read file:", "read file ", "read:", "read ", "reading "),
    "edit_file": ("edit file:", "edit file ", "edit:", "edit ", "editing "),
    "write_file": ("write file:", "write file ", "write:", "write ", "writing "),
    "delete_file": ("delete file:", "delete file ", "delete:", "delete ", "deleting "),
    "move_file": ("move file:", "move file ", "move:", "move ", "moving "),
    "run_command": ("run command:", "run command ", "execute:", "execute ", "run:", "run "),
    "search_web": (
        "search web for ",
        "search web:",
        "search web ",
        "web search for ",
        "web search:",
        "web search ",
        "search for ",
        "search:",
        "search ",
    ),
    "fetch_url": ("fetch url:", "fetch url ", "fetch:", "fetch "),
}


def truncate_text(text: str, limit: int) -> str:
    """Truncate ``text`` to at most ``limit`` characters with an ASCII ellipsis."""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _looks_like_file_path(value: str) -> bool:
    lower = value.lower()
    return any(lower.endswith(ext) for ext in _KNOWN_FILE_EXTENSIONS)


def _is_clean_non_file_id(value: str) -> bool:
    return bool(_CLEAN_IDENTIFIER_RE.fullmatch(value) and not _looks_like_file_path(value))


def _parse_qualified_mcp(
    cleaned: str,
    *,
    kind_lower: str,
    local_mcp_servers_lower: frozenset[str],
) -> tuple[str, str, bool] | None:
    m_dunder = _MCP_DUNDER_RE.fullmatch(cleaned)
    if m_dunder:
        srv, tool = str(m_dunder.group(1)), str(m_dunder.group(2))
        return srv, tool, srv.lower() in local_mcp_servers_lower

    if kind_lower in FILE_AND_EXEC_KINDS:
        return None

    m_slash = _MCP_SLASH_RE.fullmatch(cleaned)
    if m_slash:
        srv, tool = str(m_slash.group(1)), str(m_slash.group(2))
        srv_l = srv.lower()
        if srv_l not in NON_MCP_PATH_PREFIXES and not _looks_like_file_path(tool):
            return srv, tool, srv_l in local_mcp_servers_lower

    m_colon = _MCP_COLON_RE.fullmatch(cleaned)
    if m_colon:
        srv, tool = str(m_colon.group(1)), str(m_colon.group(2))
        srv_l = srv.lower()
        if (srv_l in local_mcp_servers_lower or kind_lower == "mcp") and not _looks_like_file_path(
            tool
        ):
            return srv, tool, srv_l in local_mcp_servers_lower
    return None


def _parse_mcp_reference(
    candidate: str,
    *,
    kind_lower: str,
    known_mcp_tools_lower: frozenset[str],
    local_mcp_servers_lower: frozenset[str],
) -> tuple[str, str, bool] | None:
    cleaned = candidate.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned:
        return None
    qualified = _parse_qualified_mcp(
        cleaned,
        kind_lower=kind_lower,
        local_mcp_servers_lower=local_mcp_servers_lower,
    )
    if qualified is not None:
        return qualified
    if kind_lower not in {"", "other", "mcp"}:
        return None
    if cleaned.lower() in known_mcp_tools_lower:
        return "", cleaned, True
    m_call = _CALL_PREFIX_RE.fullmatch(cleaned)
    if m_call is None:
        return None
    return _parse_mcp_reference(
        str(m_call.group(1)),
        kind_lower=kind_lower,
        known_mcp_tools_lower=known_mcp_tools_lower,
        local_mcp_servers_lower=local_mcp_servers_lower,
    )


def _infer_tool_from_input(raw_input: object) -> str:
    if not isinstance(raw_input, dict):
        return ""
    keys_lower = {str(k).lower() for k in raw_input}
    result = ""
    if keys_lower & {"commandline", "command", "cmd"}:
        result = "run_command"
    elif "query" in keys_lower and (keys_lower & {"domain", "domains"}):
        result = "search_web"
    elif keys_lower & {"path", "file_path", "filepath", "targetfile"}:
        if keys_lower & {"replacement", "edits", "old_string", "new_string"}:
            result = "edit_file"
        elif keys_lower & {"content", "contents"}:
            result = "write_file"
        elif keys_lower & {"startline", "endline", "offset", "limit"}:
            result = "read_file"
    return result


def _infer_search_or_fetch_tool(kind_lower: str, clean_title: str, raw_input: object) -> str:
    title_lower = clean_title.lower()
    if kind_lower == "fetch":
        if title_lower in _FETCH_TOOL_ALIASES:
            return title_lower
        is_web_search = "search_web" in title_lower or "web search" in title_lower
        return "search_web" if is_web_search else "fetch_url"
    if title_lower in _SEARCH_TOOL_ALIASES:
        return title_lower
    has_web_input = isinstance(raw_input, dict) and any(
        str(k).lower() in {"domain", "url"} for k in raw_input
    )
    if "web" in title_lower or has_web_input:
        return "search_web"
    return "grep_search" if "grep" in title_lower else "search"


def _infer_tool_from_kind(kind_lower: str, clean_title: str, raw_input: object) -> str:
    result = _SIMPLE_KIND_MAP.get(kind_lower, "")
    if result:
        return result
    title_lower = clean_title.lower()
    if kind_lower == "execute":
        result = title_lower if title_lower in EXECUTE_TOOL_ALIASES else "run_command"
    elif kind_lower == "read":
        result = title_lower if title_lower in _READ_TOOL_ALIASES else "read_file"
    elif kind_lower == "edit":
        if title_lower in _EDIT_TOOL_ALIASES:
            result = title_lower
        elif "write" in title_lower or "create" in title_lower:
            result = "write_file"
        else:
            result = "edit_file"
    elif kind_lower in {"search", "fetch"}:
        result = _infer_search_or_fetch_tool(kind_lower, clean_title, raw_input)
    return result


def _first_nonempty_input_str(raw_input: dict[Any, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = raw_input.get(key)
        if isinstance(val, str) and val.strip():
            return sanitize_single_line(val)
    return ""


def _extract_location_path(locations: object) -> str:
    if not isinstance(locations, list):
        return ""
    for item in locations:
        if isinstance(item, dict):
            loc_path = item.get("path")
            if isinstance(loc_path, str) and loc_path.strip():
                return sanitize_single_line(loc_path)
    return ""


def _extract_detail_from_input(tool: str, raw_input: object, locations: object) -> str:
    if isinstance(raw_input, dict):
        if tool.lower() in EXECUTE_TOOL_ALIASES:
            summary = _first_nonempty_input_str(
                raw_input, ("toolSummary", "summary", "description")
            )
            if summary:
                return summary
        detail = _first_nonempty_input_str(raw_input, _INPUT_DETAIL_KEYS)
        if detail:
            return detail
    elif isinstance(raw_input, str) and raw_input.strip():
        return sanitize_single_line(raw_input)
    return _extract_location_path(locations)


def _is_generic_detail(value: str) -> bool:
    return value.strip().rstrip(":").strip().lower() in _GENERIC_TOOL_TITLES


def _strip_redundant_prefix(tool: str, detail: str) -> str:
    if _is_generic_detail(detail):
        return ""
    low_detail = detail.lower()
    low_tool = tool.lower()
    for sep in (":", " "):
        prefix = f"{low_tool}{sep}"
        if low_detail.startswith(prefix):
            stripped = detail[len(prefix) :].strip()
            return "" if not stripped or _is_generic_detail(stripped) else stripped
    for prefix in _TOOL_PREFIX_STRIP_MAP.get(low_tool, ()):
        if low_detail.startswith(prefix):
            stripped = detail[len(prefix) :].strip()
            return "" if not stripped or _is_generic_detail(stripped) else stripped
    return detail


def _build_concise_label(
    tool: str,
    clean_title: str,
    raw_input: object,
    locations: object,
    *,
    is_mcp: bool,
) -> str:
    if tool.lower() in EXECUTE_TOOL_ALIASES and isinstance(raw_input, dict):
        summary = _first_nonempty_input_str(raw_input, ("toolSummary", "summary"))
        if summary:
            return sanitize_single_line(f"{tool}: {summary}")

    detail = ""
    if clean_title and clean_title.lower() != tool.lower():
        if not is_mcp:
            detail = _strip_redundant_prefix(tool, clean_title)
        elif not clean_title.lower().endswith(tool.lower()):
            detail = clean_title

    if not detail and not is_mcp:
        detail = _extract_detail_from_input(tool, raw_input, locations)

    if not detail or detail.lower() == tool.lower():
        return sanitize_single_line(tool)
    if detail.lower().startswith((f"{tool.lower()}:", f"{tool.lower()}(", f"{tool.lower()} ")):
        return sanitize_single_line(detail)
    return sanitize_single_line(f"{tool}: {detail}")


def _resolve_mcp_identity(  # noqa: PLR0913
    *,
    raw_tool_clean: str,
    srv_clean: str,
    kind_lower: str,
    clean_title: str,
    raw_input: object,
    locations: object,
    known_lower: frozenset[str],
    local_srvs_lower: frozenset[str],
    canonical_by_lower: dict[str, str],
) -> tuple[str, str, bool] | None:
    for cand in (raw_tool_clean, clean_title):
        if not cand:
            continue
        parsed_mcp = _parse_mcp_reference(
            cand,
            kind_lower=kind_lower,
            known_mcp_tools_lower=known_lower,
            local_mcp_servers_lower=local_srvs_lower,
        )
        if parsed_mcp is not None:
            parsed_srv, parsed_tool, is_local = parsed_mcp
            eff_srv = srv_clean or parsed_srv
            if is_local or (eff_srv and eff_srv.lower() in local_srvs_lower):
                canon = canonical_by_lower.get(parsed_tool.lower(), parsed_tool)
                return canon, sanitize_single_line(canon), True
            qualified = f"{eff_srv}/{parsed_tool}" if eff_srv else parsed_tool
            qualified = sanitize_single_line(qualified, max_len=MAX_TOOL_NAME_CHARS)
            label = _build_concise_label(qualified, clean_title, raw_input, locations, is_mcp=True)
            return qualified, label, False

    if srv_clean and raw_tool_clean and _CLEAN_IDENTIFIER_RE.fullmatch(raw_tool_clean):
        if srv_clean.lower() in local_srvs_lower:
            canon = canonical_by_lower.get(raw_tool_clean.lower(), raw_tool_clean)
            return canon, sanitize_single_line(canon), True
        qualified = sanitize_single_line(
            f"{srv_clean}/{raw_tool_clean}", max_len=MAX_TOOL_NAME_CHARS
        )
        label = _build_concise_label(qualified, clean_title, raw_input, locations, is_mcp=True)
        return qualified, label, False
    return None


def infer_acp_tool_identity(  # noqa: PLR0913
    *,
    raw_tool: str = "",
    server_name: str = "",
    kind: str = "",
    title: str = "",
    raw_input: object = None,
    locations: object = None,
    known_mcp_tools: frozenset[str] = frozenset(),
    local_mcp_servers: frozenset[str] = frozenset(),
) -> tuple[str, str, bool]:
    """Resolve ``(tool_name, concise_label, is_local_mcp)`` from ACP tool metadata."""
    kind_lower = kind.strip().lower()
    clean_title = sanitize_single_line(title)
    known_lower = frozenset(t.strip().lower() for t in known_mcp_tools if t.strip())
    local_srvs_lower = frozenset(s.strip().lower() for s in local_mcp_servers if s.strip())
    canonical_by_lower = {t.strip().lower(): t.strip() for t in known_mcp_tools if t.strip()}
    raw_tool_clean = raw_tool.strip()

    mcp_match = _resolve_mcp_identity(
        raw_tool_clean=raw_tool_clean,
        srv_clean=server_name.strip(),
        kind_lower=kind_lower,
        clean_title=clean_title,
        raw_input=raw_input,
        locations=locations,
        known_lower=known_lower,
        local_srvs_lower=local_srvs_lower,
        canonical_by_lower=canonical_by_lower,
    )
    if mcp_match is not None:
        return mcp_match

    tool = ""
    if raw_tool_clean and _CLEAN_IDENTIFIER_RE.fullmatch(raw_tool_clean):
        if raw_tool_clean.lower() in known_lower:
            canon = canonical_by_lower.get(raw_tool_clean.lower(), raw_tool_clean)
            return canon, sanitize_single_line(canon), True
        tool = raw_tool_clean

    if not tool:
        tool = _infer_tool_from_kind(kind_lower, clean_title, raw_input)
    if not tool:
        tool = _infer_tool_from_input(raw_input)
    if not tool and clean_title and _is_clean_non_file_id(clean_title):
        tool = clean_title
    if not tool:
        tool = (
            sanitize_single_line(clean_title, max_len=MAX_TOOL_NAME_CHARS) or kind_lower or "tool"
        )

    label = _build_concise_label(tool, clean_title, raw_input, locations, is_mcp=False)
    return tool, label, False


def _json_preview(value: object, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return truncate_text(value.strip(), limit)
    try:
        rendered = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        rendered = str(value)
    return truncate_text(rendered, limit)


def format_acp_arguments_preview(raw_input: object, locations: object = None) -> str:
    """Format ACP tool input arguments or locations into a bounded preview string."""
    if raw_input is not None:
        if isinstance(raw_input, dict) and not raw_input:
            return ""
        return _json_preview(raw_input, MAX_ARGUMENTS_PREVIEW_CHARS)
    if isinstance(locations, list) and locations:
        paths = [
            f"{item['path']}:{item['line']}" if item.get("line") is not None else str(item["path"])
            for item in locations
            if isinstance(item, dict) and item.get("path")
        ]
        if paths:
            return truncate_text(", ".join(paths), MAX_ARGUMENTS_PREVIEW_CHARS)
    return ""


def _extract_content_item_text(item: object) -> str:
    if isinstance(item, str):
        return item.strip()
    if not isinstance(item, dict):
        return ""
    itype = str(item.get("type") or "").lower()
    if itype == "content" and isinstance(item.get("content"), dict):
        txt = item["content"].get("text")
        return str(txt).strip() if isinstance(txt, str) else ""
    if itype == "diff":
        diff_path = str(item.get("path") or "").strip()
        return f"diff: {diff_path}" if diff_path else "diff applied"
    if itype == "terminal":
        tid = str(item.get("terminalId") or "").strip()
        return f"terminal: {tid}" if tid else ""
    txt = item.get("text")
    return str(txt).strip() if isinstance(txt, str) else ""


def _extract_content_blocks_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    items = [content] if isinstance(content, dict) else content
    if not isinstance(items, list):
        return ""
    chunks = [text for item in items if (text := _extract_content_item_text(item))]
    return "\n".join(chunks).strip()


def _extract_error_hint(raw_dict: dict[object, object]) -> str:
    err_val: object = raw_dict.get("error") or raw_dict.get("errorMessage")
    if isinstance(err_val, str):
        return err_val.strip()
    if isinstance(err_val, dict):
        msg: object = err_val.get("message")
        return (
            msg.strip()
            if isinstance(msg, str) and msg.strip()
            else _json_preview(err_val, MAX_ERROR_CHARS)
        )
    return ""


def _summarize_command_output(raw_dict: dict[object, object], err_hint: str) -> tuple[str, str]:
    stdout: object = raw_dict.get("stdout")
    stderr: object = raw_dict.get("stderr")
    exit_code: object = raw_dict.get("exitCode", raw_dict.get("exit_code"))
    out_str = stdout.strip() if isinstance(stdout, str) else ""
    err_str = stderr.strip() if isinstance(stderr, str) else ""
    is_int_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool)
    resolved_err = err_hint
    if not resolved_err and err_str:
        resolved_err = f"exit {exit_code}: {err_str}" if is_int_exit and exit_code != 0 else err_str
    elif not resolved_err and is_int_exit and exit_code != 0:
        resolved_err = f"Command exited with code {exit_code}"

    parts: list[str] = []
    if out_str:
        parts.append(out_str)
    if err_str:
        if out_str:
            parts.append(f"stderr: {err_str}")
        else:
            parts.append(
                f"exit {exit_code}: {err_str}" if is_int_exit and exit_code != 0 else err_str
            )
    elif is_int_exit:
        if not parts:
            parts.append(f"exit {exit_code}")
        elif exit_code != 0:
            parts.insert(0, f"exit {exit_code}")
    return "\n".join(parts).strip(), resolved_err


def _summarize_dict_output(raw_dict: dict[object, object]) -> tuple[str, str]:
    err_hint = _extract_error_hint(raw_dict)
    if isinstance(raw_dict.get("content"), (list, dict, str)):
        content_txt = _extract_content_blocks_text(raw_dict.get("content"))
        if content_txt:
            return content_txt, (content_txt if raw_dict.get("isError") else err_hint)

    if any(k in raw_dict for k in ("stdout", "stderr", "exitCode", "exit_code")):
        return _summarize_command_output(raw_dict, err_hint)

    for key in ("output", "result", "text", "summary", "message"):
        val: object = raw_dict.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), err_hint

    return (_json_preview(raw_dict, MAX_RESULT_PREVIEW_CHARS) if raw_dict else ""), err_hint


def _summarize_raw_output(raw_output: object) -> tuple[str, str]:
    if raw_output is None:
        return "", ""
    if isinstance(raw_output, str):
        return raw_output.strip(), ""
    if isinstance(raw_output, dict):
        return _summarize_dict_output(raw_output)
    return _json_preview(raw_output, MAX_RESULT_PREVIEW_CHARS), ""


def extract_acp_output_preview(
    *,
    raw_output: object = None,
    content: object = None,
    error_value: object = None,
    raw_status: str = "",
    is_error: bool = False,
) -> tuple[str, str]:
    """Return ``(result_preview, error_text)`` from accumulated ACP output/content fields."""
    out_text, err_hint = _summarize_raw_output(raw_output)
    content_text = _extract_content_blocks_text(content)
    combined_result = out_text or content_text
    if out_text and content_text and content_text not in out_text and out_text not in content_text:
        combined_result = f"{out_text}\n{content_text}"

    err_text = ""
    if isinstance(error_value, str):
        err_text = error_value.strip()
    elif isinstance(error_value, dict):
        err_text = str(error_value.get("message") or _json_preview(error_value, MAX_ERROR_CHARS))

    if is_error:
        final_err = err_text or err_hint or combined_result
        if not final_err:
            final_err = (
                "Cancelled"
                if raw_status.strip().lower() in _CANCELLED_STATUSES
                else "Tool call failed"
            )
        final_res = combined_result if combined_result and combined_result != final_err else ""
        return (
            truncate_text(final_res, MAX_RESULT_PREVIEW_CHARS),
            truncate_text(final_err, MAX_ERROR_CHARS),
        )

    return truncate_text(combined_result, MAX_RESULT_PREVIEW_CHARS), ""
