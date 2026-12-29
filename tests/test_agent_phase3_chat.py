"""Deterministic Qt-free tests for Phase 3 chat agent sessions, queues, and policies."""

from __future__ import annotations

import io
import json
import tarfile
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from nulz.agent import (
    AcpEngine,
    ChatAgent,
    ChatMessage,
    CodexEngine,
    ContextUsage,
    EngineConfig,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    SessionStore,
    UiAttachment,
    is_tool_allowed_by_policy,
    parse_slash_command,
)
from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from tests._agent_phase3_helpers import (
    _CODEX_FIXTURE_SCRIPT,
    _write_fixture,
)

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Policy, SessionStore, tools_chat, slash commands, ChatAgent, /selfcheck
# ---------------------------------------------------------------------------


def test_tool_policy_and_slash_command_parser():
    assert is_tool_allowed_by_policy("mcp__nulz__edit_rom_cells", "mcp_only") is True
    assert (
        is_tool_allowed_by_policy(
            "mcp__acme_kb__lookup_did", "mcp_only", mcp_server_names=("acme_kb",)
        )
        is True
    )
    assert (
        is_tool_allowed_by_policy(
            "mcp__untrusted__lookup_did", "mcp_only", mcp_server_names=("acme_kb",)
        )
        is False
    )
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
    assert parse_slash_command("/var/roms/stock.bin") is None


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
    server.start(port=0)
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

        # 2. Test tools_chat via MCP protocol: agreements, read_chat_attachment, ask_user_question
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
        assert isinstance(agr_res, dict)
        assert agr_res["result"]["isError"] is False
        assert len(agent.active_metadata().agreements) == 1

        # Store an attachment and read it back via read_chat_attachment
        aid, _apath, mime, sz = store.store_asset_bytes(
            agent.active_session_id,
            b"RPM,KNOCK\n4000,-3.5\n",
            filename="pull.csv",
            mime_type="text/csv",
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
                "params": {
                    "name": "read_chat_attachment",
                    "arguments": {"attachment_id": "att-csv"},
                },
            }
        )
        assert isinstance(read_att, dict)
        att_doc = json.loads(read_att["result"]["content"][0]["text"])
        assert "4000,-3.5" in att_doc["text"]
        assert att_doc["comment"] == "3rd gear pull"

        # ask_user_question blocks until answered via submit_question_answer
        q_result_box: list[dict[str, Any]] = []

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
                            "questions": [
                                {"question": "How much retard?", "options": ["-1 deg", "-2 deg"]}
                            ],
                        },
                    },
                }
            )
            assert isinstance(r, dict)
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
        ctrl.close(timeout=5.0)


def test_agent_mcp_http_tool_call_activity_and_acp_permission_for_known_mcp_tools(tmp_path):
    """Live /agent-mcp/dashboard calls must not EOF and ACP must allow known MCP tools."""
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
        res = {"sessionId": "acp-perm-1", "configOptions": []}
        send({"jsonrpc": "2.0", "id": mid, "result": res})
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
        upd = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": out}}
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": upd}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    acp = AcpEngine("antigravity")
    try:
        res = acp.run_turn(
            EngineConfig(
                engine="antigravity", binary_override=str(perm_script), cli_tool_policy="read_only"
            ),
            EngineTurnRequest(
                prompt="check",
                mcp_servers=(
                    McpServerEndpoint("nulz", "http://127.0.0.1:1/agent-mcp/dashboard", "tok"),
                ),
                known_mcp_tools=frozenset({"get_workspace", "read_chat_attachment"}),
            ),
        )
        verdicts = json.loads(res.text)
        assert verdicts["get_workspace"] == "allow_once"
        assert verdicts["bash"] == "reject_once"
    finally:
        acp.close()

    # 2. Live HTTP /agent-mcp/dashboard call to read_chat_attachment & get_workspace during a turn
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

        def run_turn(
            self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None
        ):
            assert "get_workspace" in request.known_mcp_tools
            assert "read_chat_attachment" in request.known_mcp_tools
            cb = callbacks or EngineTurnCallbacks()
            cb.on_thinking_delta("Reading attached file...")
            ep = request.mcp_servers[0]
            for cid, tool, args in (
                (1, "read_chat_attachment", {"attachment_id": "att-md-1"}),
                (2, "get_workspace", {}),
            ):
                http_req = Request(  # noqa: S310
                    ep.url,
                    data=json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": cid,
                            "method": "tools/call",
                            "params": {"name": tool, "arguments": args},
                        }
                    ).encode("utf-8"),
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {ep.bearer_token}",
                        "Content-Type": "application/json",
                    },
                )
                with urlopen(http_req, timeout=5.0) as resp:  # noqa: S310
                    doc = json.loads(resp.read().decode("utf-8"))
                assert doc["result"]["isError"] is False, doc
                if tool == "read_chat_attachment":
                    assert "ROTATIONAL IDLE" in doc["result"]["content"][0]["text"]
            cb.on_text_delta("Done reading attachment and workspace.")
            return EngineTurnResult(
                text="Done reading attachment and workspace.",
                thinking="Reading attached file...",
                thread_id="thr-1",
            )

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
            b"ROTATIONAL IDLE GUIDE\n",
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
        assert [a.tool for a in assistant.tool_activities] == [
            "read_chat_attachment",
            "get_workspace",
        ]
        assert all(a.status == "done" for a in assistant.tool_activities)
        part_types = [p["type"] for p in assistant.parts]
        assert part_types == ["thinking", "tool", "tool", "text"]
    finally:
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)


def test_session_switch_preserves_grant_and_acp_reloads_on_mcp_change(tmp_path):
    """Switching sessions keeps MCP grants active; ACP reloads when MCP endpoints change."""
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

    # 1. ChatAgent preserves per-session grant tokens across switches; only delete/close revokes.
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
        assert agent._grant is not None
        tok1 = agent._grant.token
        assert server.grants.find(tok1) is not None

        # GET /agent-mcp/dashboard returns 405 (not 404) and DELETE returns 204 for valid grant
        req_get = Request(  # noqa: S310
            f"{url}/agent-mcp/dashboard",
            method="GET",
            headers={"Authorization": f"Bearer {tok1}"},
        )
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req_get, timeout=5.0)  # noqa: S310
        assert exc_info.value.code == 405
        req_del = Request(  # noqa: S310
            f"{url}/agent-mcp/dashboard",
            method="DELETE",
            headers={"Authorization": f"Bearer {tok1}"},
        )
        with urlopen(req_del, timeout=5.0) as resp:  # noqa: S310
            assert resp.status == 204

        s2 = agent.create_session(title="Second").id
        assert agent._grant is not None
        tok2 = agent._grant.token
        assert tok2 != tok1
        # S1 grant remains valid while viewing S2!
        assert server.grants.find(tok1) is not None
        assert server.grants.find(tok2) is not None

        # Returning to S1 reuses tok1 (prevents 401 on live ACP MCP connections)
        agent.select_session(s1)
        assert agent._grant is not None
        assert agent._grant.token == tok1
        assert server.grants.find(tok1) is not None

        # Deleting S2 revokes only S2's grant
        agent.delete_session(s2)
        assert server.grants.find(tok2) is None
        assert server.grants.find(tok1) is not None
    finally:
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)

    # 2. AcpEngine skips session/load if mcpServers match, and reloads when token/port changes.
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
        res = {"sessionId": "acp-sig-1", "configOptions": []}
        send({"jsonrpc": "2.0", "id": mid, "result": res})
    elif m == "session/load":
        loads += 1
        srvs = params.get("mcpServers") or []
        last_tok = srvs[0]["headers"][0]["value"] if srvs else ""
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": params.get("sessionId")}})
    elif m == "session/prompt":
        txt = json.dumps({"loads": loads, "tok": last_tok})
        upd = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": txt}}
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": upd}})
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
        r2 = acp.run_turn(
            cfg, EngineTurnRequest(prompt="t2", thread_id=r1.thread_id, mcp_servers=(ep1,))
        )
        assert json.loads(r2.text) == {"loads": 0, "tok": "Bearer tok-A"}
        # Token changed -> must restart/reload with tok-B
        r3 = acp.run_turn(
            cfg, EngineTurnRequest(prompt="t3", thread_id=r1.thread_id, mcp_servers=(ep2,))
        )
        assert json.loads(r3.text) == {"loads": 1, "tok": "Bearer tok-B"}
    finally:
        acp.close()

    # 3. Codex list_models parses reasoningEffort, speed/service tiers, hidden filter & paging.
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
        assert agent_dyn._grant is not None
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
    """Titling skips greetings, flags session_title_needed on turn 2+, respects user rename."""
    from urllib.request import Request, urlopen

    from nulz.agent.chat_agent import _heuristic_title
    from nulz.settings import AgentSettings

    assert _heuristic_title("привет") is None
    assert _heuristic_title("Hi!") is None
    title_sample = _heuristic_title("Собери новую вкладку для обкатки rotational idle и графиков")
    assert title_sample is not None
    assert not title_sample.endswith("об")  # noqa: RUF001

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

        def run_turn(
            self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None
        ):
            seen_prompts.append(request.prompt)
            if '"session_title_needed":true' in request.prompt and request.mcp_servers:
                ep = request.mcp_servers[0]
                req = Request(  # noqa: S310
                    ep.url,
                    data=json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {
                                "name": "set_session_title",
                                "arguments": {"title": "Rotational Idle Tuning Tab"},
                            },
                        }
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {ep.bearer_token}",
                    },
                )
                with urlopen(req, timeout=5.0) as r:  # noqa: S310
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

        # Turn 2: substantive follow-up triggers session_title_needed -> set_session_title.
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
                "params": {
                    "name": "set_session_title",
                    "arguments": {"title": "Attempted Overwrite"},
                },
            }
        )
        assert isinstance(resp, dict)
        payload = json.loads(resp["result"]["content"][0]["text"])
        assert payload["updated"] is False
        assert payload["reason"] == "user_locked"
        assert agent.active_metadata().title == "My Custom Session"

        # New session with substantive Turn 1 requests model title immediately on Turn 1.
        s2 = agent.create_session()
        assert s2.title == "New Session"
        agent.send_message("Настрой мне первую карту зажигания на ХХ", blocking=True)  # noqa: RUF001
        assert '"session_title_needed":true' in seen_prompts[-1]
        assert agent.active_metadata().title == "Rotational Idle Tuning Tab"
        assert agent.active_metadata().title_source == "auto_model"
    finally:
        agent.close()
        server.stop()
        ctrl.close(timeout=5.0)


def test_queue_autodrain_qa_persistence_agreements_crud_and_selfcheck_tools(tmp_path: Path) -> None:
    """Queue auto-drains after /debug & empty stop(); AUQ persists Q&A; /selfcheck passes tools."""
    from urllib.request import Request, urlopen

    from nulz.agent.engine import (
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

        def run_turn(
            self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None
        ):
            prompts_seen.append(request.prompt)
            known_tools_seen.append(request.known_mcp_tools)
            if "SLOW_DEBUG" in request.prompt:
                first_turn_started.set()
                release_first_turn.wait(timeout=5.0)
                return EngineTurnResult(text="Debug done", thread_id="thr-q-1")
            if "ASK_QA" in request.prompt and request.mcp_servers:
                ep = request.mcp_servers[0]
                req = Request(  # noqa: S310
                    ep.url,
                    data=json.dumps(
                        {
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
                                            "options": [
                                                {
                                                    "label": "Yes",
                                                    "description": "abs(stft_b1 - stft_b2)",
                                                }
                                            ],
                                        }
                                    ],
                                },
                            },
                        }
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {ep.bearer_token}",
                    },
                )
                with urlopen(req, timeout=5.0) as r:  # noqa: S310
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
        ctrl.close(timeout=5.0)


def test_tool_permission_policies_interactive_approval_and_allow_all(tmp_path):
    """allow_all auto-approves MCP/CLI; read_only/ask prompts interactively with session grants."""
    from nulz.agent.engine import (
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

    # 2. AcpEngine invokes on_permission_request for external MCP tools and honors allow_all.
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
        upd = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": out}}
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": upd}})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    acp = AcpEngine("antigravity")
    try:
        # With allow_all: auto-approved without callback.
        res_all = acp.run_turn(
            EngineConfig(
                engine="antigravity", binary_override=str(perm_script), cli_tool_policy="allow_all"
            ),
            EngineTurnRequest(prompt="test"),
        )
        assert json.loads(res_all.text)["ext"] == "allow_once"

        # With read_only + on_permission_request: prompts interactively instead of silent reject.
        asked_reqs: list[ToolPermissionRequest] = []

        def _approve_cb(preq: ToolPermissionRequest) -> ToolPermissionDecision:
            asked_reqs.append(preq)
            return ToolPermissionDecision("allow_once", "Approved in test")

        res_prompt = acp.run_turn(
            EngineConfig(
                engine="antigravity", binary_override=str(perm_script), cli_tool_policy="read_only"
            ),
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
            return ModelCatalog(
                engine="antigravity", models=(ModelOption("m1", "M1"),), default_model="m1"
            )

        def run_turn(
            self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None
        ):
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

        # First prompt: engine-calibration-kb -> approve for session (second call auto-approves).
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

        # Second prompt is for "bash" (ecal_search auto-approved via mcp:engine-calibration-kb).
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
        ctrl.close(timeout=5.0)


def test_session_title_refines_when_topic_moves_past_initial_check(tmp_path: Path) -> None:
    """Auto-title on Turn 1 refines once later turns establish the substantive task."""
    from urllib.request import Request, urlopen

    from nulz.agent.engine import (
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

        def run_turn(
            self, config, request: EngineTurnRequest, callbacks: EngineTurnCallbacks | None = None
        ):
            seen_prompts.append(request.prompt)
            # Isolated one-shot auto-title worker (no MCP servers)
            if not request.mcp_servers:
                reply = refine_replies.pop(0) if refine_replies else "KEEP"
                return EngineTurnResult(text=reply)
            # Main chat turn: call set_session_title on initial check and on review in session 1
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
        req = Request(  # noqa: S310
            ep.url,
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "set_session_title", "arguments": {"title": title}},
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {ep.bearer_token}",
            },
        )
        with urlopen(req, timeout=5.0) as r:  # noqa: S310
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

        agent.send_message(
            "Посмотри в engine-calibration-kb про детонацию на высоких оборотах", blocking=True
        )
        assert '"session_title":"Доступные MCP-серверы"' in seen_prompts[-1]
        assert '"session_title_review":true' in seen_prompts[-1]
        m2 = agent.active_metadata()
        assert m2.title == "Детонация на высоких оборотах"
        assert m2.title_turns == 2

        # Turn 3 immediately after update does not re-trigger review
        agent.send_message("А на каких оборотах чаще всего возникает детонация?", blocking=True)  # noqa: RUF001
        assert '"session_title_review":true' not in seen_prompts[-1]

        # Session 2: model skips set_session_title on Turn 2 -> background refine updates it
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
        ctrl.close(timeout=5.0)
