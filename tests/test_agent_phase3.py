"""Deterministic Qt-free tests for Phase 3 chat agent core and all 6 CLI engine protocols."""

from __future__ import annotations

import base64
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sqlite3
import sys
import tarfile
import threading
import time
from typing import Any

import pytest

from nulz.agent import (
    AcpEngine,
    ChatAgent,
    ChatMessage,
    ClaudeEngine,
    CodexEngine,
    ContextUsage,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    ImageInput,
    McpServerEndpoint,
    OpenCodeHttpHelper,
    SessionStore,
    UiAttachment,
    create_engine,
    decode_token_details_proto,
    is_tool_allowed_by_policy,
    parse_slash_command,
    read_cursor_context_usage,
)
from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer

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
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown variant `{ap}`"}})
            continue
        tid = "thr-codex-1"
        threads.add(tid)
        send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": tid}}})
    elif method == "thread/resume":
        tid = params.get("threadId")
        if tid == "missing-thread":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": "Thread not found"}})
        else:
            threads.add(tid)
            send({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": tid}}})
    elif method == "turn/start":
        tid = params.get("threadId")
        send({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": "turn-1", "status": "running"}}})
        # Check approval callback for a disallowed shell tool and an allowed MCP tool
        send({"jsonrpc": "2.0", "id": "srv-1", "method": "item/commandExecution/requestApproval", "params": {"toolName": "Bash"}})
        resp1 = json.loads(sys.stdin.readline())
        send({"jsonrpc": "2.0", "id": "srv-2", "method": "item/toolCall/requestApproval", "params": {"serverName": "nulz", "toolName": "mcp__nulz__get_rom_info"}})
        resp2 = json.loads(sys.stdin.readline())
        cfg_text = open(os.path.join(os.environ["CODEX_HOME"], "config.toml"), encoding="utf-8").read()
        has_tok_env = os.environ.get("NULZ_MCP_TOKEN_NULZ") == "tok1"
        has_extra_tok = os.environ.get("NULZ_MCP_TOKEN_ACME_KB") == "tok_extra"
        send({"jsonrpc": "2.0", "method": "item/reasoning/delta", "params": {"delta": "checking-policy"}})
        reply = (
            f"codex-ok bash={resp1['result']['decision']} mcp={resp2['result']['decision']} "
            f"has_user={'user_srv' in cfg_text} has_dash={'mcp_servers.nulz' in cfg_text} "
            f"has_extra={'mcp_servers.acme_kb' in cfg_text} tok_env={has_tok_env} extra_tok={has_extra_tok}"
        )
        send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"delta": reply}})
        send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"modelContextWindow": 272000, "last": {"totalTokens": 12000, "inputTokens": 10000, "outputTokens": 2000}}}})
        send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})
    elif method == "thread/compact/start":
        send({"jsonrpc": "2.0", "method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"modelContextWindow": 272000, "last": {"totalTokens": 3000}}}})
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
            send({"type": "control_response", "response": {"request_id": req_id, "response": {"ok": True}}})
        elif sub == "supported_models":
            send({
                "type": "control_response",
                "response": {
                    "request_id": req_id,
                    "response": {
                        "models": [
                            {"value": "claude-sonnet-4-5", "displayName": "Claude Sonnet 4.5", "contextWindow": 200000, "efforts": ["low", "high"]}
                        ]
                    },
                },
            })
            break
    elif ev.get("type") == "user":
        content = (ev.get("message") or {}).get("content", "")
        if content == "/compact":
            send({
                "type": "result",
                "session_id": "claude-sess-1",
                "is_error": False,
                "result": "compacted",
                "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 2000, "outputTokens": 500, "contextWindow": 200000}},
            })
            break
        # Test can_use_tool callback for Bash vs MCP
        send({"type": "control_request", "request_id": "perm-1", "request": {"subtype": "can_use_tool", "tool_name": "Bash"}})
        p1 = json.loads(sys.stdin.readline())
        send({"type": "control_request", "request_id": "perm-2", "request": {"subtype": "can_use_tool", "tool_name": "mcp__nulz__get_live_snapshot"}})
        p2 = json.loads(sys.stdin.readline())
        b1 = p1["response"]["response"]["behavior"]
        b2 = p2["response"]["response"]["behavior"]
        send({"type": "stream_event", "session_id": "claude-sess-1", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "claude-thought"}}})
        send({"type": "stream_event", "session_id": "claude-sess-1", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": f"claude-ok strict={strict_flag} bash={b1} mcp={b2} dis={disallowed}"}}})
        send({
            "type": "result",
            "session_id": "claude-sess-1",
            "is_error": False,
            "modelUsage": {"claude-sonnet-4-5": {"inputTokens": 40000, "outputTokens": 5000, "cacheReadInputTokens": 10000, "contextWindow": 200000}},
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
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentInfo": {"name": f"fake-{mode}"}}})
    elif method == "cursor/list_available_models":
        send({"jsonrpc": "2.0", "id": mid, "result": {"models": [{"id": "cursor-auto", "displayName": "Cursor Auto", "contextWindow": 200000}]}})
    elif method == "session/new":
        session_counter += 1
        sid = f"{mode}-sess-{session_counter}"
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
                        "options": [{"value": f"{mode}-default", "name": f"{mode.title()} Default", "contextWindow": 128000}],
                    },
                    {
                        "id": "thought_level",
                        "category": "thought_level",
                        "currentValue": "medium",
                        "options": [{"value": "low", "name": "Low"}, {"value": "medium", "name": "Medium"}, {"value": "high", "name": "High"}],
                    },
                ],
            },
        })
    elif method == "session/load":
        sid = params.get("sessionId")
        if sid == "expired-session":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": "Session not found"}})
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
        send({
            "jsonrpc": "2.0",
            "id": "perm-a",
            "method": "session/request_permission",
            "params": {
                "toolCall": {"title": "run_command"},
                "options": [{"optionId": "opt_allow", "kind": "allow_once"}, {"optionId": "opt_reject", "kind": "reject_once"}],
            },
        })
        p_a = json.loads(sys.stdin.readline())
        send({
            "jsonrpc": "2.0",
            "id": "perm-b",
            "method": "session/request_permission",
            "params": {
                "toolCall": {"title": "mcp__nulz__get_rom_info"},
                "options": [{"optionId": "opt_allow", "kind": "allow_once"}, {"optionId": "opt_reject", "kind": "reject_once"}],
            },
        })
        p_b = json.loads(sys.stdin.readline())
        oa = p_a["result"]["outcome"]["optionId"]
        ob = p_b["result"]["outcome"]["optionId"]
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": f"{mode}-think"}}}})
        kimi_trust = os.environ.get("KIMI_CODE_TRUST_WORKSPACE", "")
        no_custom = "--include-default-customizations=false" in sys.argv
        reply = f"{mode}-ok sid={sid} img={has_img} shell={oa} mcp={ob} trust={kimi_trust} nocust={no_custom}"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}}})
        if mode in ("antigravity", "kimi"):
            used = 4000 if txt.strip() == "/compact" else 32000
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": used, "size": 128000}}})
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


# ---------------------------------------------------------------------------
# Engine protocol tests (all 6 CLIs)
# ---------------------------------------------------------------------------


def test_codex_engine_protocol_config_merge_policy_and_compact(tmp_path):
    script = _write_fixture(tmp_path, "fake_codex.py", _CODEX_FIXTURE_SCRIPT)
    user_codex = tmp_path / "user_codex"
    user_codex.mkdir()
    (user_codex / "auth.json").write_text('{"token":"demo"}', encoding="utf-8")
    (user_codex / "config.toml").write_text(
        '[mcp_servers.user_srv]\nurl = "http://127.0.0.1:9999/mcp"\n',
        encoding="utf-8",
    )

    engine = CodexEngine(user_codex_home=user_codex)
    try:
        cfg = EngineConfig(
            engine="codex",
            binary_override=str(script),
            model="gpt-5-codex",
            effort="medium",
            mcp_scope="inherit_harness",
            cli_tool_policy="read_only",
            cwd=tmp_path,
        )
        catalog = engine.list_models(cfg)
        assert catalog.engine == "codex"
        assert catalog.models[0].id == "gpt-5-codex"
        assert catalog.models[0].context_window == 272000
        assert catalog.models[0].supports_fast is True

        deltas: list[str] = []
        thoughts: list[str] = []
        res = engine.run_turn(
            cfg,
            EngineTurnRequest(
                prompt="Check knock retard",
                mcp_servers=(
                    McpServerEndpoint("nulz", "http://127.0.0.1:47821/agent-mcp/dashboard", "tok1"),
                    McpServerEndpoint("acme_kb", "http://127.0.0.1:47821/agent-mcp/acme_kb", "tok_extra"),
                ),
            ),
            callbacks=EngineTurnCallbacks(
                on_text_delta=deltas.append,
                on_thinking_delta=thoughts.append,
            ),
        )
        assert res.thread_id == "thr-codex-1"
        assert "bash=decline" in res.text
        assert "mcp=accept" in res.text
        assert "has_user=True" in res.text
        assert "has_dash=True" in res.text
        assert "has_extra=True" in res.text
        assert "tok_env=True" in res.text
        assert "extra_tok=True" in res.text
        assert thoughts == ["checking-policy"]
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 12000

        # Missing thread raises recoverable_thread=True
        with pytest.raises(EngineError) as exc_info:
            engine.run_turn(cfg, EngineTurnRequest(prompt="hi", thread_id="missing-thread"))
        assert exc_info.value.recoverable_thread is True

        # Compaction lowers token count
        comp = engine.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 3000
    finally:
        engine.close()


def test_claude_engine_protocol_mcp_scope_policy_and_compact(tmp_path):
    script = _write_fixture(tmp_path, "fake_claude.py", _CLAUDE_FIXTURE_SCRIPT)
    engine = ClaudeEngine()
    try:
        cfg_inherit = EngineConfig(
            engine="claude",
            binary_override=str(script),
            model="claude-sonnet-4-5",
            mcp_scope="inherit_harness",
            cli_tool_policy="read_only",
            cwd=tmp_path,
        )
        cat = engine.list_models(cfg_inherit)
        assert cat.models[0].id == "claude-sonnet-4-5"

        res = engine.run_turn(
            cfg_inherit,
            EngineTurnRequest(
                prompt="Inspect ROM",
                mcp_servers=(
                    McpServerEndpoint("nulz", "http://127.0.0.1:47821/agent-mcp/dashboard", "tok2"),
                ),
            ),
        )
        assert res.thread_id == "claude-sess-1"
        assert "strict=False" in res.text
        assert "bash=deny" in res.text
        assert "mcp=allow" in res.text
        assert "Bash" in res.text
        assert res.thinking == "claude-thought"
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 55000

        # dashboard_only passes --strict-mcp-config
        cfg_strict = replace(cfg_inherit, mcp_scope="dashboard_only")
        res_strict = engine.run_turn(
            cfg_strict,
            EngineTurnRequest(
                prompt="Strict check",
                mcp_servers=(
                    McpServerEndpoint("nulz", "http://127.0.0.1:47821/agent-mcp/dashboard", "tok2"),
                ),
            ),
        )
        assert "strict=True" in res_strict.text

        comp = engine.compact(cfg_inherit, thread_id="claude-sess-1", current_usage=res.context_usage)
        assert comp.ok is True
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 2500
    finally:
        engine.close()


def test_acp_antigravity_and_kimi_engines(tmp_path):
    script = _write_fixture(tmp_path, "fake_acp.py", _ACP_FIXTURE_SCRIPT)

    # 1. Antigravity: native image blocks, --include-default-customizations=false in dashboard_only
    agy = AcpEngine("antigravity")
    try:
        cfg = EngineConfig(
            engine="antigravity",
            binary_override=str(script),
            mcp_scope="dashboard_only",
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "antigravity"},
        )
        cat = agy.list_models(cfg)
        assert cat.models[0].id == "antigravity-default"
        assert cat.models[0].supports_images is True
        assert "high" in cat.models[0].efforts

        img_path = tmp_path / "shot.png"
        img_bytes = b"\x89PNG\r\n\x1a\n1234"
        img_path.write_bytes(img_bytes)
        res = agy.run_turn(
            cfg,
            EngineTurnRequest(
                prompt="Inspect screenshot",
                images=(ImageInput(path=img_path, mime_type="image/png", base64_data=base64.b64encode(img_bytes).decode("ascii")),),
            ),
        )
        assert "img=True" in res.text
        assert "shell=opt_reject" in res.text
        assert "mcp=opt_allow" in res.text
        assert "nocust=True" in res.text
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 32000

        # Follow-up turn on same live session must not duplicate prior turn
        deltas2: list[str] = []
        res2 = agy.run_turn(
            cfg,
            EngineTurnRequest(prompt="Follow-up question", thread_id=res.thread_id),
            callbacks=EngineTurnCallbacks(on_text_delta=deltas2.append),
        )
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in res2.text
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in "".join(deltas2)

        # Resume after process restart triggers session/load history replay; it must be suppressed
        agy.close()
        deltas3: list[str] = []
        res3 = agy.run_turn(
            cfg,
            EngineTurnRequest(prompt="After restart", thread_id=res.thread_id),
            callbacks=EngineTurnCallbacks(on_text_delta=deltas3.append),
        )
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in res3.text
        assert "REPLAYED_OLD_TURN_DO_NOT_EMIT" not in "".join(deltas3)

        comp = agy.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 4000
    finally:
        agy.close()

    # 2. Kimi Code: sets KIMI_CODE_TRUST_WORKSPACE=1 automatically
    kimi = AcpEngine("kimi")
    try:
        cfg_k = EngineConfig(
            engine="kimi",
            binary_override=str(script),
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "kimi"},
        )
        cat_k = kimi.list_models(cfg_k)
        assert cat_k.models[0].id == "kimi-default"
        res_k = kimi.run_turn(cfg_k, EngineTurnRequest(prompt="Analyze AFR"))
        assert "trust=1" in res_k.text
        assert res_k.context_usage is not None
        assert res_k.context_usage.used_tokens == 32000
    finally:
        kimi.close()


def test_cursor_engine_sqlite_protobuf_context_and_compaction(tmp_path):
    script = _write_fixture(tmp_path, "fake_cursor.py", _ACP_FIXTURE_SCRIPT)
    cursor_base = tmp_path / "cursor_chats"
    sess_dir = cursor_base / "cursor-sess-1"
    sess_dir.mkdir(parents=True)
    db_path = sess_dir / "store.db"

    # Build a real WAL-mode SQLite store.db with a protobuf-encoded TokenDetails message
    # nested inside field 2 of an outer message: input=15000, output=3000, cached=2000, window=200000
    inner_proto = (
        _proto_varint_field(1, 15000)
        + _proto_varint_field(2, 3000)
        + _proto_varint_field(3, 2000)
        + _proto_varint_field(4, 200000)
    )
    outer_proto = _proto_bytes_field(2, inner_proto)
    decoded = decode_token_details_proto(outer_proto)
    assert decoded is not None
    assert decoded["input_tokens"] == 15000
    assert decoded["window_tokens"] == 200000

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, data BLOB)")
    conn.execute("INSERT INTO blobs (data) VALUES (?)", (outer_proto,))
    conn.commit()
    conn.close()

    direct_usage = read_cursor_context_usage(db_path)
    assert direct_usage is not None
    assert direct_usage.used_tokens == 20000
    assert direct_usage.window_tokens == 200000

    cursor = AcpEngine("cursor", cursor_store_base=cursor_base)
    try:
        cfg = EngineConfig(
            engine="cursor",
            binary_override=str(script),
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "cursor"},
        )
        cat = cursor.list_models(cfg)
        assert cat.models[0].id == "cursor-auto"

        res = cursor.run_turn(cfg, EngineTurnRequest(prompt="Check ignition"))
        assert res.thread_id == "cursor-sess-1"
        assert res.context_usage is not None
        assert res.context_usage.source == "cursor_store_db"
        assert res.context_usage.used_tokens == 20000

        # Cursor compaction creates a fresh session ID via summary handoff!
        comp = cursor.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert comp.thread_id is not None
        assert comp.thread_id != res.thread_id
    finally:
        cursor.close()


def test_opencode_engine_acp_and_http_v2_context_compact(tmp_path):
    script = _write_fixture(tmp_path, "fake_opencode.py", _ACP_FIXTURE_SCRIPT)
    compacted_calls: list[str] = []

    class _MockOpenCodeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            del fmt, args

        def _send(self, code: int, body: Any) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/api/model":
                self._send(200, {"default": "openai/gpt-5", "models": [{"id": "openai/gpt-5", "name": "GPT-5", "contextWindow": 200000}]})
            elif self.path.endswith("/context"):
                used = 5000 if compacted_calls else 64000
                self._send(200, {"usedTokens": used, "contextWindow": 200000})
            else:
                self._send(404, {})

        def do_POST(self) -> None:
            if self.path.endswith("/compact"):
                compacted_calls.append(self.path)
                self._send(200, {"ok": True})
            elif self.path.endswith("/wait"):
                self._send(200, {"done": True})
            else:
                self._send(404, {})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockOpenCodeHandler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    opencode = AcpEngine("opencode", opencode_http_url=f"http://127.0.0.1:{port}")
    try:
        cfg = EngineConfig(
            engine="opencode",
            binary_override=str(script),
            cli_tool_policy="read_only",
            cwd=tmp_path,
            extra_env={"FAKE_ACP_MODE": "opencode"},
        )
        cat = opencode.list_models(cfg)
        assert cat.models[0].id == "openai/gpt-5"

        res = opencode.run_turn(cfg, EngineTurnRequest(prompt="Analyze cam phase"))
        assert res.context_usage is not None
        assert res.context_usage.used_tokens == 64000
        assert res.context_usage.source == "opencode_http_v2"

        comp = opencode.compact(cfg, thread_id=res.thread_id, current_usage=res.context_usage)
        assert comp.ok is True
        assert compacted_calls
        assert comp.after_usage is not None
        assert comp.after_usage.used_tokens == 5000
    finally:
        opencode.close()
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# Policy, SessionStore, tools_chat, slash commands, ChatAgent, /selfcheck
# ---------------------------------------------------------------------------


def test_tool_policy_and_slash_command_parser():
    assert is_tool_allowed_by_policy("mcp__nulz__edit_rom_cells", "mcp_only") is True
    assert is_tool_allowed_by_policy("mcp__acme_kb__lookup_did", "mcp_only", mcp_server_names=("acme_kb",)) is True
    assert is_tool_allowed_by_policy("mcp__untrusted__lookup_did", "mcp_only", mcp_server_names=("acme_kb",)) is False
    assert is_tool_allowed_by_policy("Read", "mcp_only") is False
    assert is_tool_allowed_by_policy("Read", "read_only") is True
    assert is_tool_allowed_by_policy("Bash", "read_only") is False
    assert is_tool_allowed_by_policy("Bash", "full", read_only_turn=False) is True
    assert is_tool_allowed_by_policy("Bash", "full", read_only_turn=True) is False

    assert parse_slash_command("/compact") == ("/compact", "")
    assert parse_slash_command("/debug check knock") == ("/debug", "check knock")
    assert parse_slash_command("/selfcheck full") == ("/selfcheck", "full")
    assert parse_slash_command("/unknown foo") == ("unknown:/unknown", "foo")
    # File paths must NOT be misclassified as slash commands!
    assert parse_slash_command("/Users/isrudoy/logs/run1.mlg") is None
    assert parse_slash_command("/tmp/stock.bin") is None


def test_session_store_atomic_export_import_and_traversal_guards(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    meta = store.create_session(title="Bench Knock Study", engine="codex", model="gpt-5")
    meta.thread_id = "secret-thread-123"
    store.save_metadata(meta)

    asset_id, _path, mime, size = store.store_asset_bytes(
        meta.id, b"hello-log-line\n", filename="excerpt.txt", mime_type="text/plain"
    )
    att = UiAttachment(
        id="att-1",
        kind="file",
        label="excerpt.txt",
        dedupe_key="file:excerpt.txt",
        comment="Check WOT knock",
        payload={"path": "/Users/private/secret/excerpt.txt"},
        asset_id=asset_id,
        mime_type=mime,
        size_bytes=size,
    )
    store.append_message(
        meta.id,
        ChatMessage(id="msg-1", role="user", text="Analyze this", attachments=(att,)),
    )

    archive = tmp_path / "export.tar.gz"
    store.export_session_archive(meta.id, archive)
    assert archive.is_file()

    # Imported session strips thread_id and host absolute paths, keeps messages & assets.
    imported = store.import_session_archive(archive)
    assert imported.id != meta.id
    assert imported.thread_id is None
    assert imported.title == "Bench Knock Study"
    msgs = store.load_messages(imported.id)
    assert len(msgs) == 1
    assert msgs[0].attachments[0].payload["path"] == "excerpt.txt"
    assert store.resolve_asset_path(imported.id, asset_id) is not None

    # Path traversal archive must be rejected!
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tar:
        info = tarfile.TarInfo(name="../escape.txt")
        data = b"pwned"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="traversal"):
        store.import_session_archive(evil_tar)

    # Size ceiling must be enforced!
    with pytest.raises(ValueError, match="safety limit"):
        store.import_session_archive(archive, max_bytes=10)


def test_chat_agent_tools_chat_queue_auto_compact_recovery_and_selfcheck(tmp_path):
    script = _write_fixture(tmp_path, "fake_codex_agent.py", _CODEX_FIXTURE_SCRIPT)
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    ctrl.store_settings(
        agent=replace(
            ctrl.settings.agent,
            engine="codex",
            cli_paths={"codex": str(script)},
            model="gpt-5-codex",
            auto_compact=True,
        )
    )
    bridge = HeadlessWorkbenchBridge(ctrl, artifacts_dir=tmp_path / "artifacts")
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    url = server.start(port=0)
    store = SessionStore(tmp_path / "sessions")
    agent = ChatAgent(
        server,
        store=store,
        engine_factory=lambda name: CodexEngine(user_codex_home=tmp_path / "no_codex"),
    )
    events = []
    agent.subscribe(events.append)

    try:
        # 1. Unknown slash command rejected without spawning CLI
        bad = agent.send_message("/bogus_cmd arg", blocking=True)
        assert bad["accepted"] is False
        assert bad.get("preserve_draft") is True

        # 2. Test tools_chat directly via MCP protocol: agreements, read_chat_attachment, ask_user_question
        agr_res = server.protocol.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "manage_session_agreements",
                    "arguments": {
                        "action": "create",
                        "title": "Max timing retard step",
                        "detail": "Limit single edit to -2.0 deg",
                    },
                },
            }
        )
        assert agr_res["result"]["isError"] is False
        assert len(agent.active_metadata().agreements) == 1

        # Store an attachment and read it back via read_chat_attachment
        aid, _apath, mime, sz = store.store_asset_bytes(
            agent.active_session_id, b"RPM,KNOCK\n4000,-3.5\n", filename="pull.csv", mime_type="text/csv"
        )
        att = UiAttachment(
            id="att-csv",
            kind="file",
            label="pull.csv",
            dedupe_key="file:pull.csv",
            comment="3rd gear pull",
            asset_id=aid,
            mime_type=mime,
            size_bytes=sz,
        )
        store.append_message(
            agent.active_session_id,
            ChatMessage(id="m-seed", role="user", text="seed", attachments=(att,)),
        )
        read_att = server.protocol.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "read_chat_attachment", "arguments": {"attachment_id": "att-csv"}},
            }
        )
        att_doc = json.loads(read_att["result"]["content"][0]["text"])
        assert "4000,-3.5" in att_doc["text"]
        assert att_doc["comment"] == "3rd gear pull"

        # ask_user_question blocks until answered via submit_question_answer
        q_result_box: list[dict] = []

        def _invoke_question() -> None:
            r = server.protocol.handle_payload(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "ask_user_question",
                        "arguments": {
                            "title": "Knock trim",
                            "questions": [{"question": "How much retard?", "options": ["-1 deg", "-2 deg"]}],
                        },
                    },
                }
            )
            q_result_box.append(r)

        q_thread = threading.Thread(target=_invoke_question, daemon=True)
        q_thread.start()
        deadline = time.monotonic() + 2.0
        req_id = None
        while time.monotonic() < deadline:
            asked = [e for e in events if e.kind == "question_asked"]
            if asked:
                req_id = asked[-1].payload["request_id"]
                break
            time.sleep(0.01)
        assert req_id is not None
        assert agent.broker.is_waiting_for_question() is True
        assert agent.submit_question_answer(req_id, {"q0": "-2 deg"}) is True
        q_thread.join(timeout=2.0)
        q_doc = json.loads(q_result_box[0]["result"]["content"][0]["text"])
        assert q_doc["cancelled"] is False
        assert q_doc["answers"]["q0"] == "-2 deg"

        # 3. Normal turn + automatic thread recovery + auto_compact when >= 80%
        meta = agent.active_metadata()
        meta.thread_id = "missing-thread"
        meta.context_usage = ContextUsage(used_tokens=230000, window_tokens=272000)
        store.save_metadata(meta)

        agent.send_message("Check knock cells", blocking=True)
        meta_after = agent.active_metadata()
        assert meta_after.thread_id == "thr-codex-1"
        assert meta_after.compaction_count >= 1
        assert any(e.kind == "turn_done" for e in events)
        # Agreements survive compaction!
        assert len(meta_after.agreements) == 1

        # 4. /debug isolated read-only turn
        agent.send_message("/debug inspect status", blocking=True)
        msgs = agent.active_messages()
        assert any(m.metadata.get("read_only") is True for m in msgs if m.role == "assistant")

        # 5. /selfcheck full runs HTTP MCP, CLI model list, read-only turn, and compact
        agent.send_message("/selfcheck full", blocking=True)
        sc_msgs = [m for m in agent.active_messages() if m.metadata.get("selfcheck")]
        assert sc_msgs
        sc_report = sc_msgs[-1].metadata["selfcheck"]
        assert sc_report["ok"] is True, sc_report
        step_names = {s["name"] for s in sc_report["steps"]}
        assert {"mcp_http", "cli_models", "cli_readonly_turn", "cli_compact"}.issubset(step_names)
    finally:
        agent.close()
        server.stop()


def test_agent_mcp_http_tool_call_activity_and_acp_permission_for_known_mcp_tools(tmp_path):
    """Regression: live /agent-mcp/dashboard calls must not EOF in _on_tool_activity, and ACP must allow known MCP tools."""
    from urllib.request import Request, urlopen

    from nulz.agent.acp_engine import AcpEngine
    from nulz.agent.engine import (
        EngineConfig,
        EngineTurnCallbacks,
        EngineTurnRequest,
        EngineTurnResult,
        McpServerEndpoint,
    )
    from nulz.controller import DashboardController
    from nulz.mcp.bridge import HeadlessWorkbenchBridge
    from nulz.mcp.grants import AuthStore
    from nulz.mcp.server import DashboardMcpServer
    from nulz.settings import AgentSettings

    # 1. ACP permission check allows known MCP tool names even when title lacks server prefix
    perm_script = tmp_path / "fake_acp_perm.py"
    perm_script.write_text(
        """import json, sys
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
pending = []
while True:
    msg = pending.pop(0) if pending else recv()
    if msg is None:
        break
    mid, m = msg.get("id"), msg.get("method")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "acp-perm-1", "configOptions": []}})
    elif m == "session/prompt":
        send({
            "jsonrpc": "2.0",
            "id": "p1",
            "method": "session/request_permission",
            "params": {
                "toolCall": {"title": "Call get_workspace", "kind": "other"},
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "reject_once", "kind": "reject_once"},
                ],
            },
        })
        r1 = recv()
        send({
            "jsonrpc": "2.0",
            "id": "p2",
            "method": "session/request_permission",
            "params": {
                "toolCall": {"title": "bash", "kind": "execute"},
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "reject_once", "kind": "reject_once"},
                ],
            },
        })
        r2 = recv()
        out = json.dumps({
            "get_workspace": r1["result"]["outcome"]["optionId"],
            "bash": r2["result"]["outcome"]["optionId"],
        })
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": out}}}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    acp = AcpEngine("antigravity")
    try:
        res = acp.run_turn(
            EngineConfig(engine="antigravity", binary_override=str(perm_script), cli_tool_policy="read_only"),
            EngineTurnRequest(
                prompt="check",
                mcp_servers=(McpServerEndpoint("nulz", "http://127.0.0.1:1/agent-mcp/dashboard", "tok"),),
                known_mcp_tools=frozenset({"get_workspace", "read_chat_attachment"}),
            ),
        )
        verdicts = json.loads(res.text)
        assert verdicts["get_workspace"] == "allow_once"
        assert verdicts["bash"] == "reject_once"
    finally:
        acp.close()

    # 2. Live HTTP /agent-mcp/dashboard call to read_chat_attachment & get_workspace during a ChatAgent turn
    ctrl = DashboardController(settings_path=tmp_path / "settings_http.json")
    ctrl.store_settings(agent=AgentSettings(engine="codex"))
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg_http"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "sessions_http")

    class _CallingEngine:
        engine_name = "codex"

        def list_models(self, config):
            raise NotImplementedError

        def run_turn(self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None):
            assert "get_workspace" in request.known_mcp_tools
            assert "read_chat_attachment" in request.known_mcp_tools
            cb = callbacks or EngineTurnCallbacks()
            cb.on_thinking_delta("Reading attached file...")
            ep = request.mcp_servers[0]
            for cid, tool, args in (
                (1, "read_chat_attachment", {"attachment_id": "att-md-1"}),
                (2, "get_workspace", {}),
            ):
                http_req = Request(
                    ep.url,
                    data=json.dumps({
                        "jsonrpc": "2.0",
                        "id": cid,
                        "method": "tools/call",
                        "params": {"name": tool, "arguments": args},
                    }).encode("utf-8"),
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {ep.bearer_token}",
                        "Content-Type": "application/json",
                    },
                )
                with urlopen(http_req, timeout=5.0) as resp:
                    doc = json.loads(resp.read().decode("utf-8"))
                assert doc["result"]["isError"] is False, doc
                if tool == "read_chat_attachment":
                    assert "ROTATIONAL IDLE" in doc["result"]["content"][0]["text"]
            cb.on_text_delta("Done reading attachment and workspace.")
            return EngineTurnResult(text="Done reading attachment and workspace.", thinking="Reading attached file...", thread_id="thr-1")

        def compact(self, *args, **kwargs):
            raise NotImplementedError

        def cancel(self):
            pass

        def close(self):
            pass

    agent = ChatAgent(server, store=store, engine_factory=lambda _n: _CallingEngine())
    try:
        aid, _p, mime, sz = store.store_asset_bytes(
            agent.active_session_id,
            "ROTATIONAL IDLE GUIDE\n".encode("utf-8"),
            filename="инструкция-выкатки-v3-7.md",
            mime_type="text/markdown",
        )
        att = UiAttachment(
            id="att-md-1",
            kind="file",
            label="инструкция-выкатки-v3-7.md",
            dedupe_key="file:guide.md",
            asset_id=aid,
            mime_type=mime,
            size_bytes=sz,
        )
        agent.send_message("Build tab", attachments=(att,), blocking=True)
        msgs = agent.active_messages()
        assistant = [m for m in msgs if m.role == "assistant"][-1]
        assert assistant.text == "Done reading attachment and workspace."
        assert [a.tool for a in assistant.tool_activities] == ["read_chat_attachment", "get_workspace"]
        assert all(a.status == "done" for a in assistant.tool_activities)
        part_types = [p["type"] for p in assistant.parts]
        assert part_types == ["thinking", "tool", "tool", "text"]
    finally:
        agent.close()
        server.stop()


def test_session_switch_preserves_grant_and_acp_reloads_on_mcp_change(tmp_path):
    """Regression: switching sessions must not revoke active MCP grants, and ACP must reload when MCP endpoints change."""
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from nulz.agent.acp_engine import AcpEngine
    from nulz.agent.codex_engine import CodexEngine
    from nulz.agent.engine import (
        EngineConfig,
        EngineTurnRequest,
        McpServerEndpoint,
    )
    from nulz.controller import DashboardController
    from nulz.mcp.bridge import HeadlessWorkbenchBridge
    from nulz.mcp.grants import AuthStore
    from nulz.mcp.protocol import McpProtocolHandler, ToolRegistry, ToolSpec
    from nulz.mcp.server import DashboardMcpServer

    # 1. ChatAgent preserves per-session grant tokens across session switching; only delete/close revokes.
    ctrl = DashboardController(settings_path=tmp_path / "s_grants.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg_grants"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    url = server.start()
    store = SessionStore(tmp_path / "sessions_grants")
    agent = ChatAgent(server, store=store)
    try:
        s1 = agent.active_session_id
        tok1 = agent._grant.token
        assert server.grants.find(tok1) is not None

        # GET /agent-mcp/dashboard returns 405 (not 404) and DELETE returns 204 for valid grant
        req_get = Request(
            f"{url}/agent-mcp/dashboard",
            method="GET",
            headers={"Authorization": f"Bearer {tok1}"},
        )
        try:
            urlopen(req_get, timeout=5.0)
            assert False, "Expected HTTP 405"
        except HTTPError as err:
            assert err.code == 405
        req_del = Request(
            f"{url}/agent-mcp/dashboard",
            method="DELETE",
            headers={"Authorization": f"Bearer {tok1}"},
        )
        with urlopen(req_del, timeout=5.0) as resp:
            assert resp.status == 204

        s2 = agent.create_session(title="Second").id
        tok2 = agent._grant.token
        assert tok2 != tok1
        # S1 grant remains valid while viewing S2!
        assert server.grants.find(tok1) is not None
        assert server.grants.find(tok2) is not None

        # Returning to S1 reuses tok1 (prevents 401 on live ACP MCP connections)
        agent.select_session(s1)
        assert agent._grant.token == tok1
        assert server.grants.find(tok1) is not None

        # Deleting S2 revokes only S2's grant
        agent.delete_session(s2)
        assert server.grants.find(tok2) is None
        assert server.grants.find(tok1) is not None
    finally:
        agent.close()
        server.stop()

    # 2. AcpEngine skips session/load when mcpServers are unchanged, but reloads when token/port changes.
    acp_script = tmp_path / "fake_acp_mcp_sig.py"
    acp_script.write_text(
        """import json, sys
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
loads = 0
last_tok = ""
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, m = msg.get("id"), msg.get("method")
    params = msg.get("params") or {}
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        srvs = params.get("mcpServers") or []
        last_tok = srvs[0]["headers"][0]["value"] if srvs else ""
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "acp-sig-1", "configOptions": []}})
    elif m == "session/load":
        loads += 1
        srvs = params.get("mcpServers") or []
        last_tok = srvs[0]["headers"][0]["value"] if srvs else ""
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": params.get("sessionId")}})
    elif m == "session/prompt":
        txt = json.dumps({"loads": loads, "tok": last_tok})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": txt}}}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    acp = AcpEngine("antigravity")
    try:
        cfg = EngineConfig(engine="antigravity", binary_override=str(acp_script))
        ep1 = McpServerEndpoint("nulz", "http://127.0.0.1:1/agent-mcp/dashboard", "tok-A")
        ep2 = McpServerEndpoint("nulz", "http://127.0.0.1:1/agent-mcp/dashboard", "tok-B")
        r1 = acp.run_turn(cfg, EngineTurnRequest(prompt="t1", mcp_servers=(ep1,)))
        assert json.loads(r1.text) == {"loads": 0, "tok": "Bearer tok-A"}
        r2 = acp.run_turn(cfg, EngineTurnRequest(prompt="t2", thread_id=r1.thread_id, mcp_servers=(ep1,)))
        assert json.loads(r2.text) == {"loads": 0, "tok": "Bearer tok-A"}
        # Token changed -> must restart/reload with tok-B
        r3 = acp.run_turn(cfg, EngineTurnRequest(prompt="t3", thread_id=r1.thread_id, mcp_servers=(ep2,)))
        assert json.loads(r3.text) == {"loads": 1, "tok": "Bearer tok-B"}
    finally:
        acp.close()

    # 3. Codex list_models parses reasoningEffort, additionalSpeedTiers/serviceTiers, hidden filter & pagination.
    codex_home = tmp_path / "fake_codex_home"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-6.2-sol", "context_window": 400000}]}),
        encoding="utf-8",
    )
    codex_script = tmp_path / "fake_codex_models.py"
    codex_script.write_text(
        """import json, os, sys
from pathlib import Path
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, m = msg.get("id"), msg.get("method")
    params = msg.get("params") or {}
    if m == "initialize":
        has_cache = (Path(os.environ["CODEX_HOME"]) / "models_cache.json").is_file()
        send_ok = {"codexHome": os.environ["CODEX_HOME"], "hasCache": has_cache}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": send_ok}) + "\\n")
        sys.stdout.flush()
    elif m == "model/list":
        if not params.get("cursor"):
            res = {
                "data": [
                    {
                        "id": "gpt-6.2-sol",
                        "displayName": "GPT-6.2-Sol",
                        "hidden": False,
                        "isDefault": True,
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": "low"},
                            {"reasoningEffort": "high"},
                            {"reasoningEffort": "xhigh"},
                        ],
                        "defaultReasoningEffort": "high",
                        "additionalSpeedTiers": ["fast"],
                    },
                    {"id": "gpt-hidden", "displayName": "Hidden", "hidden": True},
                ],
                "nextCursor": "page2",
            }
        else:
            res = {
                "data": [
                    {
                        "id": "gpt-6.2-astra",
                        "displayName": "GPT-6.2-Astra",
                        "hidden": False,
                        "serviceTiers": [{"id": "priority", "name": "Fast"}],
                    }
                ],
                "nextCursor": None,
            }
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )
    codex = CodexEngine(user_codex_home=codex_home)
    try:
        cat = codex.list_models(EngineConfig(engine="codex", binary_override=str(codex_script)))
        assert [m.id for m in cat.models] == ["gpt-6.2-sol", "gpt-6.2-astra"]
        assert cat.default_model == "gpt-6.2-sol"
        assert cat.models[0].efforts == ("low", "high", "xhigh")
        assert cat.models[0].default_effort == "high"
        assert cat.models[0].supports_fast is True
        assert cat.models[0].context_window == 400000
        assert cat.models[1].supports_fast is True
    finally:
        codex.close()

    # 4. Dynamic extra plugin MCP endpoints are discovered by ChatAgent with matching grant tokens.
    extra_reg = ToolRegistry()
    extra_reg.register(
        ToolSpec(
            name="lookup_vehicle",
            description="Lookup vehicle metadata.",
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
            handler=lambda args: {"ok": bool(args.get("query"))},
            read_only=True,
        )
    )
    ctrl_dyn = DashboardController(settings_path=tmp_path / "s_dyn.json")
    bridge_dyn = HeadlessWorkbenchBridge(ctrl_dyn)
    srv_dyn = DashboardMcpServer(
        bridge_dyn,
        auth=AuthStore(config_dir=tmp_path / "cfg_dyn"),
        port=0,
        write_runtime_file=False,
        auto_register_plugin_servers=False,
        extra_agent_servers={"acme_kb": McpProtocolHandler(extra_reg)},
    )
    srv_dyn.start()
    agent_dyn = ChatAgent(srv_dyn, store=SessionStore(tmp_path / "sessions_dyn"))
    try:
        endpoints = agent_dyn._build_mcp_endpoints(agent_dyn._grant.token)
        names = [ep.name for ep in endpoints]
        assert names == ["nulz", "acme_kb"]
        assert endpoints[1].url.endswith("/agent-mcp/acme_kb")
        assert endpoints[1].bearer_token == endpoints[0].bearer_token
    finally:
        agent_dyn.close()
        srv_dyn.stop()
        ctrl_dyn.close()


def test_session_auto_titling_and_rename_locking(tmp_path: Path) -> None:
    """Session titling skips trivial greetings, flags session_title_needed on turn 2+, and respects user rename."""
    from urllib.request import Request, urlopen
    from nulz.agent.chat_agent import _heuristic_title
    from nulz.settings import AgentSettings

    assert _heuristic_title("привет") is None
    assert _heuristic_title("Hi!") is None
    assert _heuristic_title("Собери новую вкладку для обкатки rotational idle и графиков") is not None
    assert not _heuristic_title("Собери новую вкладку для обкатки rotational idle и графиков").endswith("об")

    ctrl = DashboardController(settings_path=tmp_path / "settings_title.json")
    ctrl.store_settings(agent=AgentSettings(engine="codex"))
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg_title"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "sessions_title")

    seen_prompts: list[str] = []

    class _TitlingEngine:
        engine_name = "codex"

        def list_models(self, config):
            raise NotImplementedError

        def run_turn(self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None):
            seen_prompts.append(request.prompt)
            if '"session_title_needed":true' in request.prompt and request.mcp_servers:
                ep = request.mcp_servers[0]
                req = Request(
                    ep.url,
                    data=json.dumps({
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "set_session_title",
                            "arguments": {"title": "Rotational Idle Tuning Tab"},
                        },
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {ep.bearer_token}"},
                )
                with urlopen(req, timeout=5.0) as r:
                    body = json.loads(r.read().decode("utf-8"))
                    assert body["result"]["isError"] is False
            return EngineTurnResult(text="Done", thread_id="thr-title-1")

        def compact(self, *args, **kwargs):
            raise NotImplementedError

        def cancel(self) -> None:
            pass

        def close(self) -> None:
            pass

    agent = ChatAgent(server, store=store, engine_factory=lambda _n: _TitlingEngine())
    try:
        # Turn 1: trivial greeting keeps default title and does NOT request model title yet.
        agent.send_message("Привет", blocking=True)
        meta1 = agent.active_metadata()
        assert meta1.title == "New Session"
        assert '"session_title_needed":true' not in seen_prompts[-1]

        # Turn 2: substantive follow-up triggers session_title_needed -> model calls set_session_title.
        agent.send_message("Собери вкладку для обкатки rotational idle", blocking=True)
        meta2 = agent.active_metadata()
        assert '"session_title_needed":true' in seen_prompts[-1]
        assert meta2.title == "Rotational Idle Tuning Tab"
        assert meta2.title_source == "auto_model"

        # Turn 3: already auto-titled -> session_title_needed is no longer set.
        agent.send_message("Добавь пороги", blocking=True)
        assert '"session_title_needed":true' not in seen_prompts[-1]

        # Manual rename locks against model overwrite via set_session_title.
        agent.rename_session(meta2.id, "My Custom Session", source="user")
        resp = server.protocol.handle_payload(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "set_session_title", "arguments": {"title": "Attempted Overwrite"}},
            }
        )
        payload = json.loads(resp["result"]["content"][0]["text"])
        assert payload["updated"] is False
        assert payload["reason"] == "user_locked"
        assert agent.active_metadata().title == "My Custom Session"

        # New session with substantive Turn 1 requests model title immediately on Turn 1.
        s2 = agent.create_session()
        assert s2.title == "New Session"
        agent.send_message("Настрой мне первую карту зажигания на ХХ", blocking=True)
        assert '"session_title_needed":true' in seen_prompts[-1]
        assert agent.active_metadata().title == "Rotational Idle Tuning Tab"
        assert agent.active_metadata().title_source == "auto_model"
    finally:
        agent.close()
        server.stop()


def test_queue_autodrain_qa_persistence_agreements_crud_and_selfcheck_tools(tmp_path: Path) -> None:
    """Regression: queue auto-drains after /debug & empty stop(), AUQ persists Q&A parts, UI agreements CRUD, /selfcheck passes known_mcp_tools."""
    from urllib.request import Request, urlopen

    from nulz.agent.engine import (
        EngineTurnCallbacks,
        EngineTurnRequest,
        EngineTurnResult,
    )
    from nulz.agent.selfcheck import run_selfcheck
    from nulz.agent.types import AgentEvent, ModelCatalog, ModelOption
    from nulz.settings import AgentSettings

    ctrl = DashboardController(settings_path=tmp_path / "settings_q.json")
    ctrl.store_settings(agent=AgentSettings(engine="codex"))
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg_q"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "sessions_q")

    first_turn_started = threading.Event()
    release_first_turn = threading.Event()
    prompts_seen: list[str] = []
    known_tools_seen: list[frozenset[str]] = []

    class _QueueAndQaEngine:
        engine_name = "codex"

        def list_models(self, config):
            return ModelCatalog(
                engine="codex",
                models=(ModelOption(id="gpt-5-codex", name="GPT-5 Codex"),),
                default_model="gpt-5-codex",
            )

        def run_turn(self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None):
            prompts_seen.append(request.prompt)
            known_tools_seen.append(request.known_mcp_tools)
            if "SLOW_DEBUG" in request.prompt:
                first_turn_started.set()
                release_first_turn.wait(timeout=5.0)
                return EngineTurnResult(text="Debug done", thread_id="thr-q-1")
            if "ASK_QA" in request.prompt and request.mcp_servers:
                ep = request.mcp_servers[0]
                req = Request(
                    ep.url,
                    data=json.dumps({
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "ask_user_question",
                            "arguments": {
                                "title": "STFT Config",
                                "questions": [
                                    {
                                        "header": "Formula",
                                        "question": "Use abs()?",
                                        "options": [{"label": "Yes", "description": "abs(stft_b1 - stft_b2)"}],
                                    }
                                ],
                            },
                        },
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {ep.bearer_token}"},
                )
                with urlopen(req, timeout=5.0) as r:
                    body = json.loads(r.read().decode("utf-8"))
                    assert body["result"]["isError"] is False
                return EngineTurnResult(text="Created channel", thread_id="thr-q-1")
            return EngineTurnResult(text="OK", thread_id="thr-q-1")

        def compact(self, *args, **kwargs):
            raise NotImplementedError

        def cancel(self) -> None:
            pass

        def close(self) -> None:
            pass

    eng = _QueueAndQaEngine()
    agent = ChatAgent(server, store=store, engine_factory=lambda _n: eng)
    events: list[AgentEvent] = []
    agent.subscribe(events.append)

    try:
        # 1. Calling stop() with empty queue must NOT poison future queued messages.
        agent.stop()
        assert agent._queue.paused is False

        # 2. Queueing during /debug must auto-drain immediately after /debug finishes.
        r1 = agent.send_message("/debug SLOW_DEBUG")
        assert r1["accepted"] is True
        assert first_turn_started.wait(timeout=3.0)
        r2 = agent.send_message("Follow-up queued message")
        assert r2["accepted"] is True and r2["queued"] is True
        release_first_turn.set()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if (
                not agent.is_busy
                and any("Follow-up queued message" in p for p in prompts_seen)
                and not agent.queue_snapshot()[0]
            ):
                break
            time.sleep(0.02)
        assert any("Follow-up queued message" in p for p in prompts_seen), (
            f"status={agent.status} queue={agent.queue_snapshot()} "
            f"prompts={len(prompts_seen)} events={[(e.kind, e.payload) for e in events]}"
        )
        assert agent.queue_snapshot() == ([], False)

        # 3. ask_user_question persists structured question_answer part in assistant_msg.parts
        #    and includes 'qa' in question_resolved event.
        events.clear()
        t_qa = threading.Thread(
            target=lambda: agent.send_message("ASK_QA please", blocking=True),
            daemon=True,
        )
        t_qa.start()
        deadline = time.monotonic() + 3.0
        req_id = None
        while time.monotonic() < deadline:
            asked = [e for e in events if e.kind == "question_asked"]
            if asked:
                req_id = asked[-1].payload["request_id"]
                break
            time.sleep(0.01)
        assert req_id is not None
        assert agent.submit_question_answer(req_id, {"Formula": "Yes"}) is True
        t_qa.join(timeout=5.0)

        resolved_evs = [e for e in events if e.kind == "question_resolved"]
        assert resolved_evs and resolved_evs[-1].payload["qa"]["title"] == "STFT Config"
        assert resolved_evs[-1].payload["qa"]["items"][0]["answer"] == "Yes"

        last_assistant = [m for m in agent.active_messages() if m.role == "assistant"][-1]
        qa_parts = [p for p in last_assistant.parts if p.get("type") == "question_answer"]
        assert len(qa_parts) == 1
        assert qa_parts[0]["items"][0]["header"] == "Formula"
        assert qa_parts[0]["items"][0]["answer"] == "Yes"

        # 4. UI Agreements CRUD updates metadata and emits agreements_changed.
        agr = agent.create_agreement("Keep Map 1 stock", "Never modify Map 1 cells.")
        assert len(agent.list_agreements()) == 1
        upd = agent.update_agreement(agr.id, title="Lock Map 1", status="revoked")
        assert upd is not None and upd.title == "Lock Map 1" and upd.status == "revoked"
        assert agent.list_agreements(include_revoked=False) == []
        assert agent.delete_agreement(agr.id) is True
        assert agent.list_agreements() == []

        # 5. run_selfcheck passes server.all_tool_names() into known_mcp_tools.
        known_tools_seen.clear()
        report = run_selfcheck(
            server,
            engine=eng,
            engine_config=agent._build_engine_config(),
            full=False,
        )
        assert report.ok is True, report.to_dict()
        assert known_tools_seen and "get_dashboard_state" in known_tools_seen[-1]
    finally:
        agent.close()
        server.stop()


def test_tool_permission_policies_interactive_approval_and_allow_all(tmp_path):
    """Regression: allow_all auto-approves external MCP/CLI; read_only/ask prompts interactively and honors session grants."""
    from nulz.agent.engine import (
        EngineTurnCallbacks,
        EngineTurnRequest,
        EngineTurnResult,
        ToolPermissionDecision,
        ToolPermissionRequest,
        is_tool_allowed_by_policy,
        parse_tool_permission_request,
    )
    from nulz.agent.types import AgentEvent, ModelCatalog, ModelOption
    from nulz.settings import AgentSettings, normalize_agent

    # 1. Policy matrix & legacy "full" -> "allow_all" migration.
    migrated = normalize_agent({"cli_tool_policy": "full"})
    assert migrated.cli_tool_policy == "allow_all"
    assert is_tool_allowed_by_policy("engine-calibration-kb/ecal_bootstrap", "allow_all") is True
    assert is_tool_allowed_by_policy("bash", "allow_all") is True
    assert is_tool_allowed_by_policy("engine-calibration-kb/ecal_bootstrap", "read_only") is False
    assert is_tool_allowed_by_policy("engine-calibration-kb/ecal_bootstrap", "ask") is False
    assert is_tool_allowed_by_policy("read_file", "ask") is False
    assert is_tool_allowed_by_policy("nulz/get_workspace", "ask") is True

    parsed = parse_tool_permission_request(
        title="engine-calibration-kb/ecal_bootstrap",
        raw_input={"topic": "knock"},
    )
    assert parsed.is_mcp is True
    assert parsed.server_name == "engine-calibration-kb"
    assert parsed.tool_name == "ecal_bootstrap"
    assert parsed.scope_key == "mcp:engine-calibration-kb"

    # 2. AcpEngine invokes on_permission_request for inherited external MCP tool and honors allow_all.
    perm_script = tmp_path / "fake_acp_ext_mcp.py"
    perm_script.write_text(
        """#!/usr/bin/env python3
import json, sys
def send(o):
    sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
while True:
    msg = recv()
    if msg is None:
        break
    m = msg.get("method")
    mid = msg.get("id")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif m == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1", "configOptions": []}})
    elif m == "session/prompt":
        send({
            "jsonrpc": "2.0",
            "id": "p_ext",
            "method": "session/request_permission",
            "params": {
                "toolCall": {
                    "title": "engine-calibration-kb/ecal_bootstrap",
                    "kind": "mcp",
                    "rawInput": {"mode": "compact"},
                },
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "reject_once", "kind": "reject_once"},
                ],
            },
        })
        resp = recv()
        out = json.dumps({"ext": resp["result"]["outcome"]["optionId"]})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": out}}}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    acp = AcpEngine("antigravity")
    try:
        # With allow_all: auto-approved without callback.
        res_all = acp.run_turn(
            EngineConfig(engine="antigravity", binary_override=str(perm_script), cli_tool_policy="allow_all"),
            EngineTurnRequest(prompt="test"),
        )
        assert json.loads(res_all.text)["ext"] == "allow_once"

        # With read_only + on_permission_request: prompts interactively instead of silent reject.
        asked_reqs: list[ToolPermissionRequest] = []

        def _approve_cb(preq: ToolPermissionRequest) -> ToolPermissionDecision:
            asked_reqs.append(preq)
            return ToolPermissionDecision("allow_once", "Approved in test")

        res_prompt = acp.run_turn(
            EngineConfig(engine="antigravity", binary_override=str(perm_script), cli_tool_policy="read_only"),
            EngineTurnRequest(prompt="test", on_permission_request=_approve_cb),
        )
        assert json.loads(res_prompt.text)["ext"] == "allow_once"
        assert len(asked_reqs) == 1
        assert asked_reqs[0].server_name == "engine-calibration-kb"
        assert asked_reqs[0].tool_name == "ecal_bootstrap"
    finally:
        acp.close()

    # 3. ChatAgent interactive permission flow + session scope & allow_all grants.
    ctrl = DashboardController(settings_path=tmp_path / "perm_settings.json")
    ctrl.store_settings(agent=AgentSettings(engine="antigravity", cli_tool_policy="read_only"))
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "perm_cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "perm_sessions")

    decisions_seen: list[str] = []

    class _PermEngine:
        engine_name = "antigravity"

        def list_models(self, config):
            return ModelCatalog(engine="antigravity", models=(ModelOption("m1", "M1"),), default_model="m1")

        def run_turn(self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None):
            assert request.on_permission_request is not None
            d1 = request.on_permission_request(
                ToolPermissionRequest(
                    tool_name="ecal_bootstrap",
                    server_name="engine-calibration-kb",
                    is_mcp=True,
                )
            )
            d2 = request.on_permission_request(
                ToolPermissionRequest(
                    tool_name="ecal_search",
                    server_name="engine-calibration-kb",
                    is_mcp=True,
                )
            )
            d3 = request.on_permission_request(
                ToolPermissionRequest(
                    tool_name="bash",
                    is_mcp=False,
                )
            )
            decisions_seen.extend([d1.decision, d2.decision, d3.decision])
            return EngineTurnResult(text="Done", thread_id="thr-perm")

        def compact(self, config, **kwargs):
            raise NotImplementedError

        def cancel(self):
            pass

        def close(self):
            pass

    agent = ChatAgent(server, store=store, engine_factory=lambda _n: _PermEngine())
    agent.set_interactive_permissions(True)
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    try:
        t = threading.Thread(
            target=lambda: agent.send_message("Check ecal", blocking=True),
            daemon=True,
        )
        t.start()

        # First prompt: engine-calibration-kb -> approve for session (so second call auto-approves!).
        deadline = time.monotonic() + 3.0
        rid1 = None
        while time.monotonic() < deadline:
            asked = [e for e in events if e.kind == "permission_asked"]
            if asked:
                rid1 = asked[0].payload["request_id"]
                assert asked[0].payload["server_name"] == "engine-calibration-kb"
                break
            time.sleep(0.01)
        assert rid1 is not None
        assert agent.submit_tool_permission(rid1, "allow_scope_session") is True

        # Second prompt should be for "bash" (ecal_search auto-approved via mcp:engine-calibration-kb grant).
        deadline = time.monotonic() + 3.0
        rid2 = None
        while time.monotonic() < deadline:
            asked = [e for e in events if e.kind == "permission_asked"]
            if len(asked) >= 2:
                rid2 = asked[1].payload["request_id"]
                assert asked[1].payload["tool_name"] == "bash"
                break
            time.sleep(0.01)
        assert rid2 is not None
        assert agent.submit_tool_permission(rid2, "allow_all_session") is True
        t.join(timeout=5.0)

        assert decisions_seen == ["allow_scope_session", "allow_scope_session", "allow_all_session"]
        # Subsequent request in same session is auto-approved immediately by Allow All grant.
        auto_dec = agent.request_tool_permission(
            agent.active_session_id,
            ToolPermissionRequest(tool_name="anything_else", server_name="memgraph", is_mcp=True),
        )
        assert auto_dec.decision == "allow_all_session"
    finally:
        agent.close()
        server.stop()


def test_session_title_refines_when_topic_moves_past_initial_check(tmp_path: Path) -> None:
    """Regression: auto-title set on Turn 1 ('Доступные MCP-серверы') refines when later turns establish the real task."""
    from urllib.request import Request, urlopen

    from nulz.agent.engine import (
        EngineTurnCallbacks,
        EngineTurnRequest,
        EngineTurnResult,
    )
    from nulz.settings import AgentSettings

    ctrl = DashboardController(settings_path=tmp_path / "settings_refine.json")
    ctrl.store_settings(agent=AgentSettings(engine="codex"))
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg_refine"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "sessions_refine")

    seen_prompts: list[str] = []
    refine_replies: list[str] = ["Настройка зажигания Map 1", "Принудительное обновление"]

    class _RefineEngine:
        engine_name = "codex"

        def list_models(self, config):
            raise NotImplementedError

        def run_turn(self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None):
            seen_prompts.append(request.prompt)
            # Isolated one-shot auto-title worker (no MCP servers)
            if not request.mcp_servers:
                reply = refine_replies.pop(0) if refine_replies else "KEEP"
                return EngineTurnResult(text=reply)
            # Main chat turn: call set_session_title on initial check, and also on review in session 1
            ep = request.mcp_servers[0]
            if '"session_title_needed":true' in request.prompt:
                _call_set_title(ep, "Доступные MCP-серверы")
            elif '"session_title_review":true' in request.prompt and "детонацию" in request.prompt:
                _call_set_title(ep, "Детонация на высоких оборотах")
            return EngineTurnResult(text="Готово", thread_id="thr-refine")

        def compact(self, *args, **kwargs):
            raise NotImplementedError

        def cancel(self) -> None:
            pass

        def close(self) -> None:
            pass

    def _call_set_title(ep, title: str) -> None:
        req = Request(
            ep.url,
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "set_session_title", "arguments": {"title": title}},
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {ep.bearer_token}"},
        )
        with urlopen(req, timeout=5.0) as r:
            body = json.loads(r.read().decode("utf-8"))
            assert body["result"]["isError"] is False

    agent = ChatAgent(server, store=store, engine_factory=lambda _n: _RefineEngine())
    try:
        # Session 1: model refines title directly via set_session_title on Turn 2 review
        agent.send_message("Какие mcp доступны?", blocking=True)
        m1 = agent.active_metadata()
        assert m1.title == "Доступные MCP-серверы"
        assert m1.title_source == "auto_model"
        assert m1.title_turns == 1

        agent.send_message("Посмотри в engine-calibration-kb про детонацию на высоких оборотах", blocking=True)
        assert '"session_title":"Доступные MCP-серверы"' in seen_prompts[-1]
        assert '"session_title_review":true' in seen_prompts[-1]
        m2 = agent.active_metadata()
        assert m2.title == "Детонация на высоких оборотах"
        assert m2.title_turns == 2

        # Turn 3 immediately after update does not re-trigger review
        agent.send_message("А на каких оборотах чаще всего возникает детонация?", blocking=True)
        assert '"session_title_review":true' not in seen_prompts[-1]

        # Session 2: model does NOT call set_session_title on Turn 2 -> background refine worker updates it
        s2 = agent.create_session()
        agent.send_message("Какие mcp доступны?", blocking=True)
        assert agent.active_metadata().title == "Доступные MCP-серверы"
        assert agent.active_metadata().title_turns == 1

        # Trigger async turn so allow_auto_title=True runs the background refine worker
        agent.send_message("Давай оценим текущую таблицу зажигания Map 1", blocking=False)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = store.load_metadata(s2.id)
            if cur.title == "Настройка зажигания Map 1":
                break
            time.sleep(0.02)
        cur2 = store.load_metadata(s2.id)
        assert cur2.title == "Настройка зажигания Map 1"
        assert cur2.title_turns == 2

        # Manual request_auto_title refreshes on demand
        assert agent.request_auto_title(s2.id) is True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = store.load_metadata(s2.id)
            if cur.title == "Принудительное обновление":
                break
            time.sleep(0.02)
        cur3 = store.load_metadata(s2.id)
        assert cur3.title == "Принудительное обновление"
    finally:
        agent.close()
        server.stop()


def test_cli_discovery_windows_helpers_and_unbounded_permission_wait(tmp_path):
    from nulz.agent import cli_discovery

    assert "opencode-cli" in cli_discovery.ENGINE_BINARIES["opencode"]
    custom_env = {"PATH": "/custom/bin"}
    aug = cli_discovery.augmented_path(custom_env)
    assert "/custom/bin" in aug
    # Non-Windows returns empty kwargs dict.
    if sys.platform != "win32":
        assert cli_discovery.win32_no_window_kwargs() == {}

    # Unbounded permission wait (timeout_s=None) resolves cleanly when cancelled.
    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    store = SessionStore(tmp_path / "sessions")
    agent = ChatAgent(server, store=store)
    agent.set_interactive_permissions(True)
    from nulz.agent.engine import ToolPermissionRequest

    results: list[str] = []

    def _waiter() -> None:
        dec = agent.request_tool_permission(
            agent.active_session_id,
            ToolPermissionRequest(
                tool_name="run_command",
                title="Test wait without timeout",
                arguments_preview="echo hi",
            ),
            timeout_s=None,
        )
        results.append(dec.decision)

    t = threading.Thread(target=_waiter, daemon=True)
    t.start()
    time.sleep(0.05)
    assert t.is_alive()
    agent.cancel_all_permissions()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert results == ["deny"]
    agent.close()


def _make_exec(path: Path, *, chmod_exec: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    if chmod_exec:
        path.chmod(0o755)
    return path


def test_cli_discovery_priority_ordering_and_cache_invalidation(tmp_path, monkeypatch):
    from nulz.agent import cli_discovery

    cli_discovery.invalidate_discovery_cache()

    manual_bin = _make_exec(tmp_path / "manual" / "claude")
    env_bin = _make_exec(tmp_path / "env_dir" / "claude")
    path_dir = tmp_path / "path_dir"
    path_bin = _make_exec(path_dir / "claude")
    xdg_bin_dir = tmp_path / "xdg_bin"
    xdg_bin = _make_exec(xdg_bin_dir / "claude")

    base_env = {
        "HOME": str(tmp_path / "home"),
        "PATH": str(path_dir),
        "XDG_BIN_HOME": str(xdg_bin_dir),
        "CLAUDE_BIN": str(env_bin),
    }

    # 1. Manual override wins over env, PATH, and OS-native discovery without invoking augmented_path.
    aug_calls: list[int] = []
    orig_aug = cli_discovery.augmented_path

    def _spy_aug(*args, **kwargs):
        aug_calls.append(1)
        return orig_aug(*args, **kwargs)

    monkeypatch.setattr(cli_discovery, "augmented_path", _spy_aug)
    r_manual = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(manual_bin),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_manual is not None
    assert Path(r_manual.path) == Path(manual_bin)
    assert r_manual.source == "manual"
    assert r_manual.source_label == "manual override"
    assert aug_calls == []

    # 1a. Symlink shims (Snap / Volta argv[0] dispatch) must NOT be dereferenced.
    shim_target = _make_exec(tmp_path / "manual" / "volta-shim")
    shim_link = tmp_path / "manual" / "claude-shim"
    shim_link.symlink_to(shim_target)
    r_shim = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(shim_link),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_shim is not None
    assert Path(r_shim.path) == shim_link
    assert r_shim.source == "manual"
    monkeypatch.setattr(cli_discovery, "augmented_path", orig_aug)

    # 1b. Explicit invalid manual override must NOT silently fall back to env/PATH
    # and must NOT invoke augmented_path() when a path separator is present.
    aug_calls.clear()
    monkeypatch.setattr(cli_discovery, "augmented_path", _spy_aug)
    r_bad_manual = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(tmp_path / "missing" / "claude"),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_bad_manual is None
    assert aug_calls == []

    # 1c. Non-executable file passed as manual override on POSIX is rejected.
    non_exec_file = _make_exec(tmp_path / "manual" / "claude_noexec", chmod_exec=False)
    non_exec_file.chmod(0o644)
    r_non_exec = cli_discovery.resolve_engine_binary_info(
        "claude",
        configured_path=str(non_exec_file),
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_non_exec is None
    assert aug_calls == []
    monkeypatch.setattr(cli_discovery, "augmented_path", orig_aug)

    # 2. Env override wins over PATH and OS-native discovery.
    r_env = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_env is not None
    assert Path(r_env.path) == Path(env_bin)
    assert r_env.source == "env"

    # 2b. Bare command name in env/manual override must search PATH, never hijack via CWD.
    cwd_hijack_dir = tmp_path / "cwd_hijack"
    _make_exec(cwd_hijack_dir / "claude")
    monkeypatch.chdir(cwd_hijack_dir)
    r_bare_env = cli_discovery.resolve_engine_binary_info(
        "claude",
        env={**base_env, "CLAUDE_BIN": "claude"},
        platform="linux",
        linux_system_roots=(),
    )
    assert r_bare_env is not None
    assert Path(r_bare_env.path) == path_bin
    assert r_bare_env.source == "env"

    # 3b. Engine binary alias priority beats directory order (cursor-agent in later PATH dir
    # wins over generic 'agent' in earlier PATH dir).
    early_dir = tmp_path / "early_path"
    late_dir = tmp_path / "late_path"
    _make_exec(early_dir / "agent")
    late_cursor = _make_exec(late_dir / "cursor-agent")
    r_cursor_alias = cli_discovery.resolve_engine_binary_info(
        "cursor",
        env={"HOME": str(tmp_path / "home"), "PATH": f"{early_dir}:{late_dir}"},
        platform="linux",
        linux_system_roots=(),
    )
    assert r_cursor_alias is not None
    assert Path(r_cursor_alias.path) == late_cursor
    assert r_cursor_alias.source == "path"

    # 3. PATH wins over OS-native discovery when manual/env are unset.
    no_env_override = dict(base_env)
    no_env_override.pop("CLAUDE_BIN")
    r_path = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=no_env_override,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_path is not None
    assert Path(r_path.path) == path_bin
    assert r_path.source == "path"

    # 3c. Unreadable PATH entries raising PermissionError on stat must be skipped safely.
    unreadable_dir = tmp_path / "no_perm_dir"
    unreadable_dir.mkdir()
    orig_path_is_dir = Path.is_dir

    def _flaky_is_dir(self: Path) -> bool:
        if self == unreadable_dir:
            raise PermissionError("Access denied")
        return orig_path_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", _flaky_is_dir)
    r_after_perm = cli_discovery.resolve_engine_binary_info(
        "claude",
        env={**no_env_override, "PATH": f"{unreadable_dir}:{path_dir}"},
        platform="linux",
        linux_system_roots=(),
    )
    monkeypatch.setattr(Path, "is_dir", orig_path_is_dir)
    assert r_after_perm is not None
    assert Path(r_after_perm.path) == path_bin
    assert r_after_perm.source == "path"

    # 4. OS-native discovery resolves when PATH has no match.
    empty_path_env = dict(no_env_override, PATH="")
    r_xdg = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=empty_path_env,
        platform="linux",
        linux_system_roots=(),
    )
    assert r_xdg is not None
    assert Path(r_xdg.path) == xdg_bin
    assert r_xdg.source == "linux_xdg"

    # 5. Deterministic cache + invalidation check using an isolated synthetic binary name.
    fresh_bin_dir = tmp_path / "fresh_path"
    fresh_bin_dir.mkdir()
    cache_env = {"HOME": str(tmp_path / "empty_home"), "PATH": str(fresh_bin_dir)}
    synth_engine = "vq_test_cached_cli"
    cli_discovery.invalidate_discovery_cache(synth_engine)
    first = cli_discovery.resolve_engine_binary_info(
        synth_engine,
        env=cache_env,
        platform="linux",
        use_cache=True,
    )
    assert first is None
    created = _make_exec(fresh_bin_dir / synth_engine)
    still_cached = cli_discovery.resolve_engine_binary_info(
        synth_engine,
        env=cache_env,
        platform="linux",
        use_cache=True,
    )
    assert still_cached is None
    cli_discovery.invalidate_discovery_cache(synth_engine)
    after_invalidate = cli_discovery.resolve_engine_binary_info(
        synth_engine,
        env=cache_env,
        platform="linux",
        use_cache=True,
    )
    assert after_invalidate is not None
    assert Path(after_invalidate.path) == created
    assert after_invalidate.source == "path"

    # 6. Concurrent invalidate_discovery_cache during an in-flight scan prevents stale cache poisoning.
    race_engine = "vq_test_race_cli"
    cli_discovery.invalidate_discovery_cache(race_engine)
    orig_uncached = cli_discovery._resolve_engine_binary_uncached
    calls = {"n": 0}

    def _stale_scan(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            cli_discovery.invalidate_discovery_cache(race_engine)
            return None
        return cli_discovery.ResolvedBinary(path=str(created), source="path")

    monkeypatch.setattr(cli_discovery, "_resolve_engine_binary_uncached", _stale_scan)
    assert (
        cli_discovery.resolve_engine_binary_info(
            race_engine, env=cache_env, platform="linux", use_cache=True
        )
        is None
    )
    fresh_after_race = cli_discovery.resolve_engine_binary_info(
        race_engine, env=cache_env, platform="linux", use_cache=True
    )
    monkeypatch.setattr(cli_discovery, "_resolve_engine_binary_uncached", orig_uncached)
    assert fresh_after_race is not None
    assert Path(fresh_after_race.path) == created
    cli_discovery.invalidate_discovery_cache()


def test_cli_discovery_windows_registry_where_pathext_and_apps(tmp_path, monkeypatch):
    from nulz.agent import cli_discovery

    local_app = tmp_path / "LocalAppData"
    app_data = tmp_path / "AppData"
    home = tmp_path / "Users" / "dev"
    base_env = {
        "PATH": "",
        "PATHEXT": ".CMD;.EXE;.BAT",
        "LOCALAPPDATA": str(local_app),
        "APPDATA": str(app_data),
        "USERPROFILE": str(home),
    }

    # 1. PATHEXT order respected in PATH (.CMD before .EXE when PATHEXT puts .CMD first).
    win_path_dir = tmp_path / "win_path"
    codex_cmd = _make_exec(win_path_dir / "codex.cmd", chmod_exec=False)
    _make_exec(win_path_dir / "codex.exe", chmod_exec=False)
    r_pathext = cli_discovery.resolve_engine_binary_info(
        "codex",
        env={**base_env, "PATH": str(win_path_dir)},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_pathext is not None
    assert Path(r_pathext.path) == codex_cmd
    assert r_pathext.source == "path"

    # 2. Windows Registry App Paths / Uninstall with REG_EXPAND_SZ %LOCALAPPDATA% expansion.
    reg_agy_dir = local_app / "AntigravityInstall"
    reg_agy_exe = _make_exec(reg_agy_dir / "bin" / "agy.exe", chmod_exec=False)
    r_reg_dir = cli_discovery.resolve_engine_binary_info(
        "antigravity",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            dirs=("%LOCALAPPDATA%/AntigravityInstall",)
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_reg_dir is not None
    assert Path(r_reg_dir.path) == reg_agy_exe
    assert r_reg_dir.source == "windows_registry"

    # 2a. App Paths rejects capitalized GUI Claude.exe and relative paths, but accepts
    # lowercase stem with uppercase extension (claude.EXE).
    app_paths_dir = tmp_path / "AppPathsBin"
    _make_exec(app_paths_dir / "Claude.exe", chmod_exec=False)
    r_app_paths_gui = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            files=(str(app_paths_dir / "Claude.exe"), "claude.exe"),
            dirs=(".",),
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_app_paths_gui is None

    upper_ext_dir = tmp_path / "UpperExtBin"
    upper_claude = _make_exec(upper_ext_dir / "claude.EXE", chmod_exec=False)
    r_upper_ext = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            files=(str(upper_claude),)
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_upper_ext is not None
    assert Path(r_upper_ext.path) == upper_claude
    assert r_upper_ext.source == "windows_registry"

    # Explicit .cmd manual override succeeds even if PATHEXT only lists .EXE.
    explicit_cmd = _make_exec(tmp_path / "explicit_cmd" / "kimi.cmd", chmod_exec=False)
    r_explicit_cmd = cli_discovery.resolve_engine_binary_info(
        "kimi",
        configured_path=str(explicit_cmd),
        env={**base_env, "PATHEXT": ".EXE"},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_explicit_cmd is not None
    assert Path(r_explicit_cmd.path) == explicit_cmd
    assert r_explicit_cmd.source == "manual"

    # 2b. Claude Desktop GUI folder (AnthropicClaude\claude.exe) is NOT treated as CLI,
    # Registry Uninstall root with capitalized Claude.exe is rejected by exact-case matching,
    # nested resources/opencode-cli.exe beats root OpenCode.exe, and Claude Desktop managed
    # CLI under APPDATA\Claude\claude-code\* uses natural version sorting (1.10.0 > 1.9.0).
    _make_exec(local_app / "AnthropicClaude" / "claude.exe", chmod_exec=False)
    reg_gui_claude_dir = tmp_path / "AnthropicClaudeApp"
    _make_exec(reg_gui_claude_dir / "Claude.exe", chmod_exec=False)
    r_claude_gui_ignored = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            dirs=(str(reg_gui_claude_dir),)
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_claude_gui_ignored is None

    reg_oc_dir = tmp_path / "OpenCodeInstall"
    _make_exec(reg_oc_dir / "OpenCode.exe", chmod_exec=False)
    reg_oc_cli = _make_exec(reg_oc_dir / "resources" / "opencode-cli.exe", chmod_exec=False)
    r_reg_oc = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(
            dirs=(str(reg_oc_dir),)
        ),
        where_runner=lambda _n, _e: (),
    )
    assert r_reg_oc is not None
    assert Path(r_reg_oc.path) == reg_oc_cli
    assert r_reg_oc.source == "windows_registry"

    _make_exec(app_data / "Claude" / "claude-code" / "1.9.0" / "claude.exe", chmod_exec=False)
    managed_claude = _make_exec(
        app_data / "Claude" / "claude-code" / "1.10.0" / "claude.exe", chmod_exec=False
    )
    r_claude_managed = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_claude_managed is not None
    assert Path(r_claude_managed.path) == managed_claude
    assert r_claude_managed.source == "windows_known_dir"

    # 2c. Windows PATHEXT ignores non-CreateProcess script extensions (.js/.vbs) and suffixless shims,
    # _clean_windows_registry_path strips MSI quoted icon indexes, and PROGRAMFILES is matched case-insensitively.
    js_only_dir = tmp_path / "win_js_only"
    _make_exec(js_only_dir / "kimi.js", chmod_exec=False)
    _make_exec(js_only_dir / "kimi", chmod_exec=False)
    r_win_nonexec = cli_discovery.resolve_engine_binary_info(
        "kimi",
        env={**base_env, "PATH": str(js_only_dir), "PATHEXT": ".JS;.VBS;.CMD;.EXE"},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_win_nonexec is None
    assert cli_discovery._clean_windows_registry_path('"C:\\App\\foo.exe,0"') == "C:\\App\\foo.exe"
    assert (
        cli_discovery._windows_display_icon_parent(
            "%LOCALAPPDATA%\\Programs\\OpenCode\\OpenCode.exe"
        )
        == "%LOCALAPPDATA%\\Programs\\OpenCode"
    )
    assert cli_discovery._windows_display_icon_parent("claude.exe") == ""
    assert cli_discovery._windows_display_icon_parent("%LOCALAPPDATA%") == ""
    pf_dir = tmp_path / "ProgFiles"
    pf_codex = _make_exec(pf_dir / "nodejs" / "codex.cmd", chmod_exec=False)
    r_pf = cli_discovery.resolve_engine_binary_info(
        "codex",
        env={**base_env, "PROGRAMFILES": str(pf_dir)},
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_pf is not None
    assert Path(r_pf.path) == pf_codex
    assert r_pf.source == "windows_known_dir"

    # 3. Windows where.exe ignores cwd matches when cwd is not on PATH, and uses no-window kwargs.
    cwd_fake_dir = tmp_path / "cwd_fake"
    cwd_fake_oc = _make_exec(cwd_fake_dir / "opencode.exe", chmod_exec=False)
    monkeypatch.chdir(cwd_fake_dir)
    r_where_cwd_ignored = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda name, _e: (str(cwd_fake_oc),) if name == "opencode" else (),
    )
    assert r_where_cwd_ignored is None

    where_bin = _make_exec(tmp_path / "where_dir" / "opencode.exe", chmod_exec=False)
    r_where = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda name, _e: (str(where_bin),) if name == "opencode" else (),
    )
    assert r_where is not None
    assert Path(r_where.path) == where_bin
    assert r_where.source == "windows_where"

    captured_kwargs: dict[str, object] = {}

    class _FakeCompleted:
        returncode = 0
        stdout = f"{where_bin}\n"

    def _fake_run(cmd, **kwargs):
        captured_kwargs["cmd"] = cmd
        captured_kwargs.update(kwargs)
        return _FakeCompleted()

    monkeypatch.setattr(cli_discovery.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        cli_discovery,
        "win32_no_window_kwargs",
        lambda **_kw: {"creationflags": 0x08000000},
    )
    found_lines = cli_discovery._run_windows_where("opencode", base_env)
    assert found_lines == (str(where_bin),)
    assert captured_kwargs["cmd"] == ["where.exe", "opencode"]
    assert captured_kwargs["creationflags"] == 0x08000000
    assert captured_kwargs["errors"] == "replace"
    assert captured_kwargs["stdin"] is cli_discovery.subprocess.DEVNULL

    # 4. %LOCALAPPDATA%\Microsoft\WindowsApps resolution.
    winapps_claude = _make_exec(
        local_app / "Microsoft" / "WindowsApps" / "claude.exe", chmod_exec=False
    )
    r_winapps = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_winapps is not None
    assert Path(r_winapps.path) == winapps_claude
    assert r_winapps.source == "windows_apps"

    # 5. Desktop resource directory fallback (OpenCode desktop resources).
    desktop_oc = _make_exec(
        local_app / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe",
        chmod_exec=False,
    )
    r_desktop = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_desktop is not None
    assert Path(r_desktop.path) == desktop_oc
    assert r_desktop.source == "windows_known_dir"

    # 6. Negative fallback when missing everywhere on Windows.
    r_missing = cli_discovery.resolve_engine_binary_info(
        "kimi",
        configured_path=str(tmp_path / "does-not-exist" / "kimi.exe"),
        env=base_env,
        platform="win32",
        registry_reader=lambda _e, _n: cli_discovery.WindowsRegistryHint(),
        where_runner=lambda _n, _e: (),
    )
    assert r_missing is None


def test_cli_discovery_macos_app_bundles_login_shell_and_linux_xdg(tmp_path):
    from nulz.agent import cli_discovery

    # --- macOS ---
    mac_home = tmp_path / "mac_home"
    apps_dir = tmp_path / "Applications"
    agy_bundle_bin = _make_exec(
        apps_dir / "Antigravity.app" / "Contents" / "Resources" / "app" / "bin" / "agy"
    )
    oc_bundle_bin = _make_exec(
        apps_dir / "OpenCode.app" / "Contents" / "MacOS" / "opencode-cli"
    )
    # GUI binary with capital C must NOT match lowercase `claude` even on case-insensitive APFS.
    _make_exec(apps_dir / "Claude.app" / "Contents" / "MacOS" / "Claude")

    mac_env = {"HOME": str(mac_home), "PATH": ""}
    r_agy = cli_discovery.resolve_engine_binary_info(
        "antigravity",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path="",
    )
    assert r_agy is not None
    assert Path(r_agy.path) == agy_bundle_bin
    assert r_agy.source == "macos_app"

    r_oc = cli_discovery.resolve_engine_binary_info(
        "opencode",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path="",
    )
    assert r_oc is not None
    assert Path(r_oc.path) == oc_bundle_bin
    assert r_oc.source == "macos_app"

    # Capitalized GUI binary in Claude.app/Contents/MacOS/Claude must be rejected.
    r_claude_gui_only = cli_discovery.resolve_engine_binary_info(
        "claude",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path="",
    )
    assert r_claude_gui_only is None

    # Login-shell PATH snapshot wins over .app bundle on macOS.
    login_dir = tmp_path / "mac_login_bin"
    login_codex = _make_exec(login_dir / "codex")
    r_login = cli_discovery.resolve_engine_binary_info(
        "codex",
        env=mac_env,
        platform="darwin",
        macos_app_roots=(apps_dir,),
        macos_system_roots=(),
        macos_login_path=str(login_dir),
    )
    assert r_login is not None
    assert Path(r_login.path) == login_codex
    assert r_login.source == "login_shell_path"

    # Login-shell output extraction ignores noisy profile banners; fish shell joins $PATH with ':'.
    noisy = (
        "Welcome banner\n"
        f"{cli_discovery._LOGIN_PATH_START}/opt/homebrew/bin:/usr/bin{cli_discovery._LOGIN_PATH_END}\n"
        "trailing\n"
    )
    assert cli_discovery._extract_login_path_output(noisy) == "/opt/homebrew/bin:/usr/bin"
    fish_cmd = cli_discovery._macos_login_path_command("/opt/homebrew/bin/fish")
    assert fish_cmd[0].endswith("fish") and "string join :" in fish_cmd[-1]
    assert cli_discovery._macos_login_path_command("/opt/homebrew/bin/nu")[0] == "/bin/zsh"

    # --- Linux XDG / Snap / Flatpak / Linuxbrew ---
    lin_home = tmp_path / "lin_home"
    snap_bin = tmp_path / "snap_bin"
    flatpak_bin = tmp_path / "flatpak_bin"
    brew_bin = tmp_path / "linuxbrew_bin"
    xdg_data = tmp_path / "xdg_data"
    oc_xdg = _make_exec(xdg_data / "opencode" / "bin" / "opencode")
    codex_snap = _make_exec(snap_bin / "codex")
    agy_brew = _make_exec(brew_bin / "agy")

    lin_env = {
        "HOME": str(lin_home),
        "PATH": "",
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_DATA_DIRS": "",
    }
    sys_roots = (snap_bin, flatpak_bin, brew_bin)

    r_lin_oc = cli_discovery.resolve_engine_binary_info(
        "opencode", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_oc is not None
    assert Path(r_lin_oc.path) == oc_xdg
    assert r_lin_oc.source == "linux_xdg"

    r_lin_codex = cli_discovery.resolve_engine_binary_info(
        "codex", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_codex is not None
    assert Path(r_lin_codex.path) == codex_snap
    assert r_lin_codex.source == "linux_xdg"

    r_lin_agy = cli_discovery.resolve_engine_binary_info(
        "antigravity", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_agy is not None
    assert Path(r_lin_agy.path) == agy_brew
    assert r_lin_agy.source == "linux_xdg"

    # Negative fallback on Linux.
    r_lin_missing = cli_discovery.resolve_engine_binary_info(
        "kimi", env=lin_env, platform="linux", linux_system_roots=sys_roots
    )
    assert r_lin_missing is None
    # Empty engine name must not synthesize `<XDG_DATA_HOME>/bin`.
    empty_eng_dirs = cli_discovery._linux_xdg_and_shim_dirs("", lin_env, system_roots=sys_roots)
    assert (xdg_data / "bin") not in empty_eng_dirs


def test_chat_agent_load_models_cache_isolated_by_binary_override(tmp_path):
    from nulz.agent.types import ModelCatalog, ModelOption

    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    store = SessionStore(tmp_path / "sessions")
    calls: list[str] = []

    class _ProbeEngine:
        def __init__(self, engine_name: str) -> None:
            self.engine_name = engine_name
            self.closed = False

        def list_models(self, config):
            calls.append(config.binary_override)
            tag = config.binary_override or "default"
            return ModelCatalog(
                engine=self.engine_name,
                models=(ModelOption(id=f"m-{tag}", name=f"Model {tag}"),),
                default_model=f"m-{tag}",
                binary_path=tag,
                binary_source="manual" if config.binary_override else "path",
            )

        def close(self) -> None:
            self.closed = True

    agent = ChatAgent(server, store=store, engine_factory=_ProbeEngine)
    try:
        c_def = agent.load_models(engine_name="codex", force=False)
        assert c_def.default_model == "m-default"

        # Previewing an alternate binary_override must NOT poison the default cache entry.
        c_alt = agent.load_models(
            engine_name="codex", binary_override="/alt/v2/codex", force=True
        )
        assert c_alt.default_model == "m-/alt/v2/codex"

        c_def_again = agent.load_models(engine_name="codex", force=False)
        assert c_def_again.default_model == "m-default"

        # Distinct binary overrides resolve independently even when force=False.
        c_v3 = agent.load_models(
            engine_name="codex", binary_override="/alt/v3/codex", force=False
        )
        assert c_v3.default_model == "m-/alt/v3/codex"
        assert calls == ["", "/alt/v2/codex", "/alt/v3/codex"]
    finally:
        agent.close()
        server.stop()
