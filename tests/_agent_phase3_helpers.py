"""Shared fake CLI fixtures and protobuf encoding helpers for Phase 3 agent tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Local Python subprocess fixtures simulating all 6 CLI wire protocols
# ---------------------------------------------------------------------------

_CODEX_FIXTURE_SCRIPT = r"""
import json, os, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

threads = set()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"serverInfo": {"name": "fake-codex"}}})
    elif method == "model/list":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "data": [
                    {
                        "id": "gpt-5-codex",
                        "displayName": "GPT-5 Codex",
                        "contextWindow": 272000,
                        "supportedReasoningEfforts": ["low", "medium", "high"],
                        "defaultReasoningEffort": "medium",
                        "supportsFast": True,
                        "isDefault": True,
                    }
                ]
            },
        })
    elif method == "thread/start":
        ap = params.get("approvalPolicy")
        if ap != "on-request":
            err = {"code": -32602, "message": f"unknown variant `{ap}`"}
            send({"jsonrpc": "2.0", "id": mid, "error": err})
            continue
        tid = "thr-codex-1"
        threads.add(tid)
        send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": tid}}})
    elif method == "thread/resume":
        tid = params.get("threadId")
        if tid == "missing-thread":
            err = {"code": -32001, "message": "Thread not found"}
            send({"jsonrpc": "2.0", "id": mid, "error": err})
        else:
            threads.add(tid)
            send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": tid}}})
    elif method == "turn/start":
        tid = params.get("threadId")
        turn_res = {"turn": {"id": "turn-1", "status": "running"}}
        send({"jsonrpc": "2.0", "id": mid, "result": turn_res})
        # Check approval callback for a disallowed shell tool and an allowed MCP tool
        send({
            "jsonrpc": "2.0",
            "id": "srv-1",
            "method": "item/commandExecution/requestApproval",
            "params": {"toolName": "Bash"},
        })
        resp1 = json.loads(sys.stdin.readline())
        send({
            "jsonrpc": "2.0",
            "id": "srv-2",
            "method": "item/toolCall/requestApproval",
            "params": {"serverName": "nulz", "toolName": "mcp__nulz__get_rom_info"},
        })
        resp2 = json.loads(sys.stdin.readline())
        cfg_path = os.path.join(os.environ["CODEX_HOME"], "config.toml")
        cfg_text = open(cfg_path, encoding="utf-8").read()
        has_tok_env = os.environ.get("NULZ_MCP_TOKEN_NULZ") == "tok1"
        has_extra_tok = os.environ.get("NULZ_MCP_TOKEN_ACME_KB") == "tok_extra"
        send({
            "jsonrpc": "2.0",
            "method": "item/reasoning/delta",
            "params": {"delta": "checking-policy"},
        })
        reply = (
            f"codex-ok bash={resp1['result']['decision']} mcp={resp2['result']['decision']} "
            f"has_user={'user_srv' in cfg_text} has_dash={'mcp_servers.nulz' in cfg_text} "
            f"has_extra={'mcp_servers.acme_kb' in cfg_text} "
            f"tok_env={has_tok_env} extra_tok={has_extra_tok}"
        )
        send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"delta": reply}})
        usage = {
            "modelContextWindow": 272000,
            "last": {"totalTokens": 12000, "inputTokens": 10000, "outputTokens": 2000},
        }
        send({
            "jsonrpc": "2.0",
            "method": "thread/tokenUsage/updated",
            "params": {"tokenUsage": usage},
        })
        send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})
    elif method == "thread/compact/start":
        usage = {"modelContextWindow": 272000, "last": {"totalTokens": 3000}}
        send({
            "jsonrpc": "2.0",
            "method": "thread/tokenUsage/updated",
            "params": {"tokenUsage": usage},
        })
        send({"jsonrpc": "2.0", "method": "thread/compacted", "params": {}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"status": "completed"}})
    elif method == "turn/interrupt":
        send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
"""

_CLAUDE_FIXTURE_SCRIPT = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

strict_flag = "--strict-mcp-config" in sys.argv
disallowed = ""
if "--disallowedTools" in sys.argv:
    disallowed = sys.argv[sys.argv.index("--disallowedTools") + 1]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    ev = json.loads(line)
    if ev.get("type") == "control_request":
        req_id = ev.get("request_id")
        sub = (ev.get("request") or {}).get("subtype")
        if sub == "initialize":
            send({
                "type": "control_response",
                "response": {"request_id": req_id, "response": {"ok": True}},
            })
        elif sub == "supported_models":
            model_entry = {
                "value": "claude-sonnet-4-5",
                "displayName": "Claude Sonnet 4.5",
                "contextWindow": 200000,
                "efforts": ["low", "high"],
            }
            send({
                "type": "control_response",
                "response": {
                    "request_id": req_id,
                    "response": {"models": [model_entry]},
                },
            })
            break
    elif ev.get("type") == "user":
        content = (ev.get("message") or {}).get("content", "")
        if content == "/compact":
            usage = {"inputTokens": 2000, "outputTokens": 500, "contextWindow": 200000}
            send({
                "type": "result",
                "session_id": "claude-sess-1",
                "is_error": False,
                "result": "compacted",
                "modelUsage": {"claude-sonnet-4-5": usage},
            })
            break
        # Test can_use_tool callback for Bash vs MCP
        send({
            "type": "control_request",
            "request_id": "perm-1",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash"},
        })
        p1 = json.loads(sys.stdin.readline())
        send({
            "type": "control_request",
            "request_id": "perm-2",
            "request": {
                "subtype": "can_use_tool",
                "tool_name": "mcp__nulz__get_live_snapshot",
            },
        })
        p2 = json.loads(sys.stdin.readline())
        b1 = p1["response"]["response"]["behavior"]
        b2 = p2["response"]["response"]["behavior"]
        send({
            "type": "stream_event",
            "session_id": "claude-sess-1",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "thinking_delta", "thinking": "claude-thought"},
            },
        })
        txt = f"claude-ok strict={strict_flag} bash={b1} mcp={b2} dis={disallowed}"
        send({
            "type": "stream_event",
            "session_id": "claude-sess-1",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": txt},
            },
        })
        usage = {
            "inputTokens": 40000,
            "outputTokens": 5000,
            "cacheReadInputTokens": 10000,
            "contextWindow": 200000,
        }
        send({
            "type": "result",
            "session_id": "claude-sess-1",
            "is_error": False,
            "modelUsage": {"claude-sonnet-4-5": usage},
        })
        break
"""

_ACP_FIXTURE_SCRIPT = r"""
import json, os, sys

mode = os.environ.get("FAKE_ACP_MODE", "antigravity")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

session_counter = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        info = {"protocolVersion": 1, "agentInfo": {"name": f"fake-{mode}"}}
        send({"jsonrpc": "2.0", "id": mid, "result": info})
    elif method == "cursor/list_available_models":
        model_info = {
            "id": "cursor-auto",
            "displayName": "Cursor Auto",
            "contextWindow": 200000,
        }
        send({"jsonrpc": "2.0", "id": mid, "result": {"models": [model_info]}})
    elif method == "session/new":
        session_counter += 1
        sid = f"{mode}-sess-{session_counter}"
        model_opt = {
            "value": f"{mode}-default",
            "name": f"{mode.title()} Default",
            "contextWindow": 128000,
        }
        thought_opts = [
            {"value": "low", "name": "Low"},
            {"value": "medium", "name": "Medium"},
            {"value": "high", "name": "High"},
        ]
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "sessionId": sid,
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "currentValue": f"{mode}-default",
                        "options": [model_opt],
                    },
                    {
                        "id": "thought_level",
                        "category": "thought_level",
                        "currentValue": "medium",
                        "options": thought_opts,
                    },
                ],
            },
        })
    elif method == "session/load":
        sid = params.get("sessionId")
        if sid == "expired-session":
            err = {"code": -32001, "message": "Session not found"}
            send({"jsonrpc": "2.0", "id": mid, "error": err})
        else:
            # Real ACP servers (such as agy acp) replay prior turn chunks during session/load.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "REPLAYED_OLD_TURN_DO_NOT_EMIT"},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid}})
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
    elif method == "session/prompt":
        sid = params.get("sessionId")
        blocks = params.get("prompt") or []
        has_img = any(isinstance(b, dict) and b.get("type") == "image" for b in blocks)
        txt = blocks[0].get("text", "") if blocks else ""
        # Ask permission for a mutating shell command and an MCP tool
        perm_opts = [
            {"optionId": "opt_allow", "kind": "allow_once"},
            {"optionId": "opt_reject", "kind": "reject_once"},
        ]
        send({
            "jsonrpc": "2.0",
            "id": "perm-a",
            "method": "session/request_permission",
            "params": {"toolCall": {"title": "run_command"}, "options": perm_opts},
        })
        p_a = json.loads(sys.stdin.readline())
        send({
            "jsonrpc": "2.0",
            "id": "perm-b",
            "method": "session/request_permission",
            "params": {"toolCall": {"title": "mcp__nulz__get_rom_info"}, "options": perm_opts},
        })
        p_b = json.loads(sys.stdin.readline())
        oa = p_a["result"]["outcome"]["optionId"]
        ob = p_b["result"]["outcome"]["optionId"]
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": f"{mode}-think"},
                },
            },
        })
        kimi_trust = os.environ.get("KIMI_CODE_TRUST_WORKSPACE", "")
        no_custom = "--include-default-customizations=false" in sys.argv
        reply = (
            f"{mode}-ok sid={sid} img={has_img} shell={oa} mcp={ob} "
            f"trust={kimi_trust} nocust={no_custom}"
        )
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": reply},
                },
            },
        })
        if mode in ("antigravity", "kimi"):
            used = 4000 if txt.strip() == "/compact" else 32000
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "usage_update", "used": used, "size": 128000},
                },
            })
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
"""


def _write_fixture(tmp_path: Path, name: str, script: str) -> Path:
    path = tmp_path / name
    path.write_text(script.lstrip(), encoding="utf-8")
    return path


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _proto_varint_field(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _proto_bytes_field(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload
