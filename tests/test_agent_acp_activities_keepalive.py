"""Unit and integration tests for ACP tool activity tracking and keepalive TTL."""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest

from nulz.agent import (
    AcpEngine,
    ChatAgent,
    EngineConfig,
    EngineError,
    EngineTurnCallbacks,
    EngineTurnRequest,
    EngineTurnResult,
    McpServerEndpoint,
    SessionStore,
    ToolActivityRecord,
)
from nulz.agent import acp_engine as acp_engine_mod
from nulz.agent.acp_tool_activity import AcpToolActivityTracker
from nulz.agent.acp_tool_parse import (
    extract_acp_output_preview,
    infer_acp_tool_identity,
)
from nulz.agent.engine import (
    ToolPermissionRequest,
    parse_tool_permission_request,
    sanitize_single_line,
)
from nulz.agent.types import ModelCatalog, ModelOption
from nulz.controller import DashboardController
from nulz.mcp.bridge import HeadlessWorkbenchBridge
from nulz.mcp.grants import AuthStore
from nulz.mcp.server import DashboardMcpServer
from nulz.settings import AgentSettings

if TYPE_CHECKING:
    from pathlib import Path

    from nulz.agent.types import AgentEvent


class _ManualClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def test_label_sanitization_and_acp_tool_identity_classification() -> None:
    """Multiline scripts, file paths, web searches, and MCP names classify cleanly."""
    multiline_script = "python3 - <<'PY'\nimport json\nfor i in range(50):\n    print(i)\nPY"
    sanitized = sanitize_single_line(multiline_script)
    assert "\n" not in sanitized and "\r" not in sanitized
    assert sanitized == "python3 - <<'PY' ..."

    # Colon header line joins with the following non-empty line.
    assert sanitize_single_line("Run command:\n  pytest -q tests/  ") == (
        "Run command: pytest -q tests/"
    )

    # Multiline run_command without explicit toolName resolves to run_command + single-line label.
    tool, label, is_local = infer_acp_tool_identity(
        kind="execute",
        title=multiline_script,
        raw_input={"CommandLine": multiline_script},
        known_mcp_tools=frozenset({"get_workspace"}),
        local_mcp_servers=frozenset({"nulz"}),
    )
    assert tool == "run_command"
    assert label == "run_command: python3 - <<'PY' ..."
    assert "\n" not in label
    assert is_local is False

    # toolSummary takes precedence for concise run_command labels.
    tool_sum, label_sum, _ = infer_acp_tool_identity(
        kind="execute",
        title=multiline_script,
        raw_input={"CommandLine": multiline_script, "toolSummary": "Inspect ROM checksum"},
    )
    assert tool_sum == "run_command"
    assert label_sum == "run_command: Inspect ROM checksum"

    # A shell command mentioning a dashboard MCP tool name must NOT be classified as local MCP.
    tool_cmd_mention, _lbl_mention, is_local_mention = infer_acp_tool_identity(
        kind="execute",
        title="python3 -c 'print(\"get_workspace\")'",
        known_mcp_tools=frozenset({"get_workspace"}),
        local_mcp_servers=frozenset({"nulz"}),
    )
    assert tool_cmd_mention == "run_command"
    assert is_local_mention is False

    # File paths with slashes under kind="read"/"edit" must NOT be misclassified as MCP tools.
    tool_read, label_read, is_local_read = infer_acp_tool_identity(
        kind="read",
        title="docs/features.md",
        known_mcp_tools=frozenset({"get_workspace"}),
        local_mcp_servers=frozenset({"nulz"}),
    )
    assert tool_read == "read_file"
    assert label_read == "read_file: docs/features.md"
    assert is_local_read is False

    # Web search infers search_web and concise query label.
    tool_web, label_web, is_local_web = infer_acp_tool_identity(
        kind="search",
        title="Search web for ACP session update spec",
        raw_input={"query": "ACP session update spec"},
    )
    assert tool_web == "search_web"
    assert label_web == "search_web: ACP session update spec"
    assert is_local_web is False

    # Local dashboard MCP tool resolves to bare canonical tool name for deduplication.
    tool_dash, label_dash, is_local_dash = infer_acp_tool_identity(
        kind="other",
        title="mcp__nulz__get_workspace",
        known_mcp_tools=frozenset({"get_workspace"}),
        local_mcp_servers=frozenset({"nulz"}),
    )
    assert tool_dash == "get_workspace"
    assert label_dash == "get_workspace"
    assert is_local_dash is True

    # External MCP tool stays server/tool and is NOT marked local.
    tool_ext, label_ext, is_local_ext = infer_acp_tool_identity(
        kind="mcp",
        title="engine-calibration-kb/ecal_bootstrap",
        known_mcp_tools=frozenset({"get_workspace"}),
        local_mcp_servers=frozenset({"nulz"}),
    )
    assert tool_ext == "engine-calibration-kb/ecal_bootstrap"
    assert label_ext == "engine-calibration-kb/ecal_bootstrap"
    assert is_local_ext is False

    # Permission parser sanitizes multiline execute titles and preserves full command in args.
    perm = parse_tool_permission_request(
        kind="execute",
        title=multiline_script,
        tool_call_id="tc-cmd-1",
    )
    assert perm.tool_name == "run_command"
    assert perm.scope_key == "tool:run_command"
    assert "\n" not in perm.display_label
    assert "import json" in perm.arguments_preview
    assert perm.tool_call_id == "tc-cmd-1"

    # File path under execute/edit/read is not misclassified as an MCP server (mcp_only guard).
    perm_script = parse_tool_permission_request(kind="execute", title="scripts/check_hygiene.py")
    assert perm_script.is_mcp is False
    assert perm_script.tool_name == "run_command"

    perm_edit_path = parse_tool_permission_request(kind="edit", title="docs/features.md")
    assert perm_edit_path.is_mcp is False
    assert perm_edit_path.tool_name == "edit_file"
    assert perm_edit_path.scope_key == "tool:edit_file"

    perm_edit_tool = parse_tool_permission_request(
        kind="edit", tool_name="edit_file", title="docs/features.md"
    )
    assert perm_edit_tool.is_mcp is False

    perm_edit_nulz = parse_tool_permission_request(
        kind="edit", title="edit nulz/foo.py", mcp_server_names=("nulz",)
    )
    assert perm_edit_nulz.is_mcp is False
    assert perm_edit_nulz.tool_name == "edit_file"

    perm_exec_alias = parse_tool_permission_request(kind="execute", title="exec_command")
    assert perm_exec_alias.is_mcp is False
    assert perm_exec_alias.tool_name == "exec_command"

    # External mcp__<srv>__<tool> colliding with a local tool name must NOT classify as local MCP.
    ext_t, ext_l, ext_local = infer_acp_tool_identity(
        raw_tool="mcp__ext__get_workspace",
        known_mcp_tools=frozenset({"get_workspace"}),
        local_mcp_servers=frozenset({"nulz"}),
    )
    assert ext_t == "ext/get_workspace"
    assert ext_l == "ext/get_workspace"
    assert ext_local is False

    # Generic ACP titles fall back to rawInput detail instead of "read_file: file" etc.
    for kind_val, title_val, raw_in, expected_tool, expected_label in (
        ("read", "Read file", {"Path": "/repo/a.py"}, "read_file", "read_file: /repo/a.py"),
        (
            "execute",
            "Run command",
            {"CommandLine": "pytest -q"},
            "run_command",
            "run_command: pytest -q",
        ),
        (
            "execute",
            "Execute",
            {"CommandLine": "pytest -q"},
            "run_command",
            "run_command: pytest -q",
        ),
        (
            "search",
            "Search web",
            {"query": "knock control"},
            "search_web",
            "search_web: knock control",
        ),
        ("edit", "Edit file", {"Path": "/repo/b.py"}, "edit_file", "edit_file: /repo/b.py"),
        (
            "fetch",
            "Fetch URL",
            {"url": "https://example.com"},
            "fetch_url",
            "fetch_url: https://example.com",
        ),
        ("read", "Read", {"Path": "/repo/a.py"}, "read_file", "read_file: /repo/a.py"),
        ("search", "Search", {"query": "foo"}, "search", "search: foo"),
    ):
        t_res, l_res, is_loc = infer_acp_tool_identity(
            kind=kind_val, title=title_val, raw_input=raw_in
        )
        assert (t_res, l_res, is_loc) == (expected_tool, expected_label, False)

    # Extensionless filenames under kind="read" keep canonical tool name instead of filename.
    t_mk, l_mk, is_loc_mk = infer_acp_tool_identity(
        kind="read", title="Makefile", raw_input={"Path": "/repo/Makefile"}
    )
    assert (t_mk, l_mk, is_loc_mk) == ("read_file", "read_file: Makefile", False)

    # Mixed-case execute alias (e.g. "Bash") honors toolSummary case-insensitively.
    t_bash, l_bash, _ = infer_acp_tool_identity(
        raw_tool="Bash",
        kind="execute",
        title="ls -la",
        raw_input={"command": "ls -la", "toolSummary": "List dir"},
    )
    assert (t_bash, l_bash) == ("Bash", "Bash: List dir")


def test_acp_tracker_duration_output_dedup_and_permissions() -> None:
    """Tracker measures real execution duration, suppresses duplicates, and handles permissions."""
    clock = _ManualClock(50.0)
    tracker = AcpToolActivityTracker(
        known_mcp_tools=frozenset({"get_workspace", "read_rom_table"}),
        local_mcp_servers=frozenset({"nulz"}),
        clock=clock,
    )

    # 1. read_file lifecycle: running emitted once, terminal record persists real duration & output.
    rec_run, persist_run = tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-read-1",
            "kind": "read",
            "title": "Read nulz/agent/chat_turn.py",
            "status": "in_progress",
            "rawInput": {"Path": "nulz/agent/chat_turn.py"},
        }
    )
    assert rec_run is not None and rec_run.status == "running" and persist_run is False
    assert rec_run.tool == "read_file"
    assert rec_run.label == "read_file: nulz/agent/chat_turn.py"

    # Duplicate in_progress update does not emit a second running event.
    clock.advance(0.05)
    dup_run, dup_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-read-1",
            "status": "in_progress",
        }
    )
    assert dup_run is None and dup_persist is False

    clock.advance(0.125)
    rec_done, persist_done = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-read-1",
            "status": "completed",
            "content": [{"type": "content", "content": {"type": "text", "text": "def execute()"}}],
        }
    )
    assert rec_done is not None and persist_done is True
    assert rec_done.status == "done"
    assert rec_done.duration_ms == 175
    assert rec_done.result_preview == "def execute()"
    assert "chat_turn.py" in rec_done.arguments_preview

    # Late duplicate completion for the same toolCallId is ignored.
    late_rec, late_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-read-1",
            "status": "completed",
        }
    )
    assert late_rec is None and late_persist is False

    # 2. Interactive permission wait is excluded from run_command execution duration_ms,
    #    and approval never produces "Approved via session Allow All" boilerplate.
    multiline_cmd = "python3 -c '\nimport sys\nprint(42)\n'"
    tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-cmd-1",
            "kind": "execute",
            "title": multiline_cmd,
            "status": "pending",
            "rawInput": {"CommandLine": multiline_cmd},
        }
    )
    clock.advance(8.0)  # Operator spent 8 seconds inspecting the permission card.
    preq_cmd = parse_tool_permission_request(
        kind="execute",
        title=multiline_cmd,
        raw_input={"CommandLine": multiline_cmd},
        tool_call_id="tc-cmd-1",
    )
    tracker.on_permission_approved(preq_cmd)
    clock.advance(0.24)  # Actual command execution time is 240 ms.
    rec_cmd, persist_cmd = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-cmd-1",
            "status": "completed",
            "rawOutput": {"stdout": "42\n", "stderr": "", "exitCode": 0},
        }
    )
    assert rec_cmd is not None and persist_cmd is True
    assert rec_cmd.tool == "run_command"
    assert "\n" not in rec_cmd.label
    assert rec_cmd.duration_ms == 240
    assert rec_cmd.result_preview == "42"
    assert "Approved via" not in rec_cmd.result_preview

    # 3. Denied permission records one sanitized error and suppresses ACP's cancelled follow-up.
    tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-deny-1",
            "kind": "execute",
            "title": "rm -rf /tmp/foo\necho done",
            "status": "pending",
        }
    )
    preq_deny = parse_tool_permission_request(
        kind="execute",
        title="rm -rf /tmp/foo\necho done",
        tool_call_id="tc-deny-1",
    )
    rec_deny = tracker.on_permission_denied(preq_deny, "Denied by operator")
    assert rec_deny is not None
    assert rec_deny.tool == "run_command"
    assert rec_deny.status == "error"
    assert "\n" not in rec_deny.label
    assert rec_deny.label.endswith("(denied)")
    assert rec_deny.error == "Denied by operator"

    dup_cancel, dup_cancel_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-deny-1",
            "status": "cancelled",
        }
    )
    assert dup_cancel is None and dup_cancel_persist is False

    # 4. Local MCP deduplication: pending ACP -> authoritative MCP -> ACP completed suppressed.
    mcp_run, mcp_run_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-mcp-1",
            "title": "mcp__nulz__get_workspace",
            "status": "in_progress",
        }
    )
    assert mcp_run is not None and mcp_run.tool == "get_workspace" and mcp_run_persist is False
    tracker.mark_local_mcp_completed("get_workspace", "{}")
    mcp_dup, mcp_dup_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-mcp-1",
            "status": "completed",
            "rawOutput": {"ok": True},
        }
    )
    assert mcp_dup is None and mcp_dup_persist is False

    # Single-shot local MCP (MCP finishes before ACP note arrives) is also deduplicated.
    tracker.mark_local_mcp_completed("read_rom_table", '{"table_id":"ign"}')
    single_dup, single_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-mcp-2",
            "title": "nulz/read_rom_table",
            "status": "completed",
        }
    )
    assert single_dup is None and single_persist is False

    # 5. Explicit durationMs from server is honored, and dangling calls flush on finalize_pending.
    exp_rec, exp_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-web-1",
            "kind": "search",
            "title": "search_web",
            "status": "completed",
            "rawInput": {"query": "ECU knock control"},
            "rawOutput": {"summary": "Found 3 docs"},
            "_meta": {"durationMs": 412},
        }
    )
    assert exp_rec is not None and exp_persist is True
    assert exp_rec.tool == "search_web"
    assert exp_rec.label == "search_web: ECU knock control"
    assert exp_rec.duration_ms == 412
    assert exp_rec.result_preview == "Found 3 docs"

    tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-open-1",
            "kind": "edit",
            "title": "Edit nulz/foo.py",
            "status": "in_progress",
            "content": [{"type": "diff", "path": "nulz/foo.py"}],
        }
    )
    clock.advance(0.08)
    flushed = tracker.finalize_pending(stopped=False)
    assert len(flushed) == 1
    assert flushed[0].tool == "edit_file"
    assert flushed[0].status == "done"
    assert flushed[0].duration_ms == 80
    assert flushed[0].result_preview == "diff: nulz/foo.py"

    # Error preview helper extracts stderr / non-zero exit codes cleanly.
    res_p, err_p = extract_acp_output_preview(
        raw_output={"stdout": "", "stderr": "Permission denied", "exitCode": 126},
        raw_status="failed",
        is_error=True,
    )
    assert res_p == ""
    assert "126" in err_p and "Permission denied" in err_p


def test_chat_agent_acp_persists_all_tools_in_chat_json_without_permission_duplicates(
    tmp_path: Path,
) -> None:
    """End-to-end ACP turn persists read_file, search_web, run_command, and MCP tools cleanly."""
    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    acp_script = tmp_path / "fake_acp_tools.py"
    acp_script.write_text(
        f"import json, sys, time\nfrom pathlib import Path\n"
        f"from urllib.request import Request, urlopen\n\n"
        f"SYNC_DIR = Path({json.dumps(str(sync_dir))})\n"
        """
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None

mcp_url = ""
mcp_auth = ""
turn_idx = 0

while True:
    msg = recv()
    if msg is None:
        break
    mid, method = msg.get("id"), msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        srvs = params.get("mcpServers") or []
        if srvs:
            mcp_url = srvs[0]["url"]
            mcp_auth = srvs[0]["headers"][0]["value"]
        res_new = {"sessionId": "acp-tools-1", "configOptions": []}
        send({"jsonrpc": "2.0", "id": mid, "result": res_new})
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
    elif method == "session/prompt":
        turn_idx += 1
        sid = params.get("sessionId")

        # 1. read_file (auto-allowed, no permission request)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-read",
                "kind": "read",
                "title": "Read nulz/agent/chat_turn.py",
                "status": "in_progress",
                "rawInput": {"Path": "nulz/agent/chat_turn.py"},
            },
        }})
        time.sleep(0.025)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-read",
                "status": "completed",
                "rawOutput": "def execute_chat_turn(): ...",
            },
        }})

        # 2. search_web (auto-allowed, no permission request)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-web",
                "kind": "search",
                "title": "search_web",
                "status": "in_progress",
                "rawInput": {"query": "ACP tool_call schema"},
            },
        }})
        time.sleep(0.025)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-web",
                "status": "completed",
                "content": [
                    {"type": "content", "content": {"type": "text", "text": "ACP v1 spec summary"}}
                ],
            },
        }})

        # 3. run_command with multiline script + permission request (approved via session Allow All)
        script_body = "python3 - <<'PY'\\nimport sys\\nprint('calibrated-ok')\\nPY"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-cmd",
                "kind": "execute",
                "title": script_body,
                "status": "pending",
                "rawInput": {"CommandLine": script_body},
            },
        }})
        send({
            "jsonrpc": "2.0",
            "id": "perm-cmd",
            "method": "session/request_permission",
            "params": {
                "toolCall": {
                    "toolCallId": "tc-cmd",
                    "kind": "execute",
                    "title": script_body,
                    "rawInput": {"CommandLine": script_body},
                },
                "options": [
                    {"optionId": "allow_once", "kind": "allow_once"},
                    {"optionId": "reject_once", "kind": "reject_once"},
                ],
            },
        })
        perm_resp = recv()
        assert perm_resp["result"]["outcome"]["optionId"] == "allow_once"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-cmd",
                "status": "in_progress",
            },
        }})
        time.sleep(0.03)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-cmd",
                "status": "completed",
                "rawOutput": {"stdout": "calibrated-ok\\n", "stderr": "", "exitCode": 0},
            },
        }})
        # Wait until the ACP reader thread has recorded tc-cmd completion before
        # issuing the out-of-band local MCP HTTP call in step 4.
        cmd_flag = SYNC_DIR / f"cmd_done_{turn_idx}.flag"
        sync_deadline = time.monotonic() + 5.0
        while not cmd_flag.exists() and time.monotonic() < sync_deadline:
            time.sleep(0.005)

        # 4. Dashboard MCP tool call (goes through local MCP HTTP AND emits ACP notifications)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-mcp",
                "kind": "other",
                "title": "mcp__nulz__get_workspace",
                "status": "in_progress",
                "rawInput": {},
            },
        }})
        http_req = Request(
            mcp_url,
            data=json.dumps({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "get_workspace", "arguments": {}},
            }).encode("utf-8"),
            method="POST",
            headers={"Authorization": mcp_auth, "Content-Type": "application/json"},
        )
        with urlopen(http_req, timeout=5.0) as resp:
            mcp_doc = json.loads(resp.read().decode("utf-8"))
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-mcp",
                "status": "completed",
                "rawOutput": mcp_doc.get("result"),
            },
        }})

        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "All checks complete."},
            },
        }})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )

    ctrl = DashboardController(settings_path=tmp_path / "settings.json")
    ctrl.store_settings(
        agent=AgentSettings(
            engine="antigravity",
            cli_paths={"antigravity": str(acp_script)},
            cli_tool_policy="read_only",
        )
    )
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "sessions")
    agent = ChatAgent(server, store=store)
    agent.set_interactive_permissions(True)
    events: list[AgentEvent] = []
    cmd_done_turns = 0

    def _on_event(ev: AgentEvent) -> None:
        nonlocal cmd_done_turns
        events.append(ev)
        if (
            ev.kind == "tool_activity"
            and ev.payload.get("tool") == "run_command"
            and ev.payload.get("status") == "done"
        ):
            cmd_done_turns += 1
            (sync_dir / f"cmd_done_{cmd_done_turns}.flag").write_text("ok", encoding="utf-8")

    agent.subscribe(_on_event)

    try:
        # Turn 1: approve run_command with "allow_all_session" to verify no Allow All boilerplate.
        worker = threading.Thread(
            target=lambda: agent.send_message("Inspect workspace and run script", blocking=True),
            daemon=True,
        )
        worker.start()

        deadline = time.monotonic() + 5.0
        perm_req_id = None
        while time.monotonic() < deadline:
            asked = [e for e in events if e.kind == "permission_asked"]
            if asked:
                perm_req_id = asked[0].payload["request_id"]
                assert asked[0].payload["tool_name"] == "run_command"
                assert "\n" not in asked[0].payload["display_label"]
                break
            time.sleep(0.01)
        assert perm_req_id is not None
        assert agent.submit_tool_permission(perm_req_id, "allow_all_session") is True
        worker.join(timeout=10.0)
        assert not worker.is_alive()

        # Turn 2: session Allow All auto-approves run_command without interactive prompt;
        # still must NOT inject "Approved via session Allow All" into chat.json!
        agent.send_message("Run again", blocking=True)

        # Verify persisted chat.json directly on disk.
        chat_path = store.session_dir(agent.active_session_id) / "chat.json"
        chat_doc = json.loads(chat_path.read_text(encoding="utf-8"))
        assistant_docs = [m for m in chat_doc["messages"] if m["role"] == "assistant"]
        assert len(assistant_docs) == 2

        for msg_doc in assistant_docs:
            acts = msg_doc["tool_activities"]
            assert [a["tool"] for a in acts] == [
                "read_file",
                "search_web",
                "run_command",
                "get_workspace",
            ]
            assert all(a["status"] == "done" for a in acts)
            assert all("\n" not in a["tool"] and "\n" not in a["label"] for a in acts)
            assert all("Approved via session Allow All" not in a["result_preview"] for a in acts)

            by_tool = {a["tool"]: a for a in acts}
            assert by_tool["read_file"]["label"] == "read_file: nulz/agent/chat_turn.py"
            assert by_tool["read_file"]["duration_ms"] >= 10
            assert "execute_chat_turn" in by_tool["read_file"]["result_preview"]

            assert by_tool["search_web"]["label"] == "search_web: ACP tool_call schema"
            assert by_tool["search_web"]["duration_ms"] >= 10
            assert "ACP v1 spec summary" in by_tool["search_web"]["result_preview"]

            assert by_tool["run_command"]["label"] == "run_command: python3 - <<'PY' ..."
            assert by_tool["run_command"]["duration_ms"] >= 15
            assert by_tool["run_command"]["result_preview"] == "calibrated-ok"

            tool_parts = [p["activity"] for p in msg_doc["parts"] if p["type"] == "tool"]
            assert [p["tool"] for p in tool_parts] == [
                "read_file",
                "search_web",
                "run_command",
                "get_workspace",
            ]
    finally:
        agent.close()
        server.stop()
        ctrl.close()


def test_acp_keepalive_reuses_process_across_long_idle_gaps_and_respects_liveness_and_shutdown(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Idle gaps > 5 min reuse ACP process up to raised TTL; dead/reset shut down cleanly."""
    assert acp_engine_mod.KEEPALIVE_TTL_S >= 3600.0

    pid_script = tmp_path / "fake_acp_keepalive.py"
    pid_script.write_text(
        """import json, os, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

loads = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    mid, method = msg.get("id"), msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        res_new = {"sessionId": "ka-sess-1", "configOptions": []}
        send({"jsonrpc": "2.0", "id": mid, "result": res_new})
    elif method == "session/load":
        loads += 1
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": params.get("sessionId")}})
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
    elif method == "session/prompt":
        payload = json.dumps({"pid": os.getpid(), "loads": loads})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params.get("sessionId"),
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": payload},
            },
        }})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )

    clock = _ManualClock(1000.0)
    monkeypatch.setattr(acp_engine_mod.time, "monotonic", clock)

    engine = AcpEngine("antigravity")
    cfg = EngineConfig(engine="antigravity", binary_override=str(pid_script), cwd=tmp_path)
    ep = McpServerEndpoint("nulz", "http://127.0.0.1:1/agent-mcp/dashboard", "tok-ka")
    try:
        r1 = engine.run_turn(cfg, EngineTurnRequest(prompt="turn 1", mcp_servers=(ep,)))
        info1 = json.loads(r1.text)
        assert info1["loads"] == 0

        # 15 minutes idle (> old 300s TTL): must reuse the exact same ACP process without reload.
        clock.advance(900.0)
        r2 = engine.run_turn(
            cfg, EngineTurnRequest(prompt="turn 2", thread_id=r1.thread_id, mcp_servers=(ep,))
        )
        info2 = json.loads(r2.text)
        assert info2["pid"] == info1["pid"]
        assert info2["loads"] == 0

        # Another 45 minutes idle (60 min after turn 1, 45 min after turn 2): still reused.
        clock.advance(2700.0)
        r3 = engine.run_turn(
            cfg, EngineTurnRequest(prompt="turn 3", thread_id=r1.thread_id, mcp_servers=(ep,))
        )
        info3 = json.loads(r3.text)
        assert info3["pid"] == info1["pid"]
        assert info3["loads"] == 0

        # Exceeding the raised TTL recycles the process and reloads the session cleanly.
        clock.advance(acp_engine_mod.KEEPALIVE_TTL_S + 60.0)
        r4 = engine.run_turn(
            cfg, EngineTurnRequest(prompt="turn 4", thread_id=r1.thread_id, mcp_servers=(ep,))
        )
        info4 = json.loads(r4.text)
        assert info4["pid"] != info1["pid"]
        assert info4["loads"] == 1

        # Liveness check: if the process dies within TTL, the next turn respawns cleanly.
        assert engine._rpc is not None
        engine._rpc.proc.terminate()
        engine._rpc.proc.wait(timeout=5.0)
        clock.advance(30.0)
        r5 = engine.run_turn(
            cfg, EngineTurnRequest(prompt="turn 5", thread_id=r1.thread_id, mcp_servers=(ep,))
        )
        info5 = json.loads(r5.text)
        assert info5["pid"] != info4["pid"]
        assert info5["loads"] == 1

        # Custom configurable keepalive_ttl_s overrides module default.
        short_engine = AcpEngine("antigravity", keepalive_ttl_s=120.0)
        try:
            s1 = short_engine.run_turn(cfg, EngineTurnRequest(prompt="s1", mcp_servers=(ep,)))
            p_short_1 = json.loads(s1.text)["pid"]
            clock.advance(60.0)
            s2 = short_engine.run_turn(
                cfg, EngineTurnRequest(prompt="s2", thread_id=s1.thread_id, mcp_servers=(ep,))
            )
            assert json.loads(s2.text)["pid"] == p_short_1
            clock.advance(180.0)
            s3 = short_engine.run_turn(
                cfg, EngineTurnRequest(prompt="s3", thread_id=s1.thread_id, mcp_servers=(ep,))
            )
            assert json.loads(s3.text)["pid"] != p_short_1
        finally:
            short_engine.close()
    finally:
        engine.close()
        assert engine._rpc is None

    # Clean shutdown on active session reset/deletion via ChatAgent.
    ctrl = DashboardController(settings_path=tmp_path / "ka_settings.json")
    ctrl.store_settings(
        agent=AgentSettings(
            engine="antigravity",
            cli_paths={"antigravity": str(pid_script)},
        )
    )
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "ka_cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "ka_sessions")
    agent = ChatAgent(server, store=store)
    try:
        agent.send_message("Warm up keepalive", blocking=True)
        eng = agent._engine
        assert isinstance(eng, AcpEngine)
        assert eng._rpc is not None and eng._rpc.alive

        # Deleting the active session cleanly shuts down the keepalive subprocess asynchronously.
        agent.delete_session(agent.active_session_id)
        assert agent._engine is None
        deadline = time.monotonic() + 3.0
        while eng._rpc is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert eng._rpc is None
    finally:
        agent.close()
        server.stop()
        ctrl.close()


def test_acp_tracker_call_id_refinement_mcp_race_and_non_acp_permissions(tmp_path: Path) -> None:
    """Verify call_id propagation, HTTP/ACP race safety, and Codex/ACP permission fallback."""
    clock = _ManualClock(200.0)
    tracker = AcpToolActivityTracker(
        known_mcp_tools=frozenset({"get_workspace", "write_rom_table"}),
        local_mcp_servers=frozenset({"nulz"}),
        clock=clock,
    )

    # 1. Late identity refinement updates tool & label cleanly while preserving call_id.
    rec_p, persist_p = tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-late-1",
            "kind": "other",
            "title": "",
            "status": "pending",
        }
    )
    assert rec_p is not None and persist_p is False
    assert rec_p.call_id == "tc-late-1"
    assert rec_p.tool == "other"

    clock.advance(0.05)
    rec_ip, persist_ip = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-late-1",
            "kind": "execute",
            "title": "pytest -q",
            "status": "in_progress",
            "rawInput": {"CommandLine": "pytest -q"},
        }
    )
    assert rec_ip is not None and persist_ip is False
    assert rec_ip.call_id == "tc-late-1"
    assert rec_ip.tool == "run_command"
    assert rec_ip.label == "run_command: pytest -q"

    clock.advance(0.11)
    rec_d, persist_d = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-late-1",
            "status": "completed",
            "rawOutput": {"stdout": "5 passed", "exitCode": 0},
        }
    )
    assert rec_d is not None and persist_d is True
    assert rec_d.call_id == "tc-late-1"
    assert rec_d.tool == "run_command"
    assert rec_d.label == "run_command: pytest -q"
    assert rec_d.duration_ms == 110
    roundtrip = ToolActivityRecord.from_dict(rec_d.to_dict())
    assert roundtrip.call_id == "tc-late-1"
    assert "call_id" not in ToolActivityRecord(tool="x", label="x", status="done").to_dict()

    # 2. HTTP MCP completes BEFORE ACP in_progress: no dangling running spinner, no duplicate,
    #    and an unrelated failed ACP call (e.g. SafetyDeniedError) is NOT suppressed by a done MCP.
    assert tracker.mark_local_mcp_completed("get_workspace", "{}", status="done") == ""
    race_run, race_run_p = tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-race-1",
            "title": "mcp__nulz__get_workspace",
            "status": "in_progress",
            "rawInput": {},
        }
    )
    assert race_run is None and race_run_p is False
    race_done, race_done_p = tracker.record_note(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc-race-1",
            "status": "completed",
        }
    )
    assert race_done is None and race_done_p is False

    tracker.mark_local_mcp_completed("write_rom_table", "{}", status="done")
    err_rec, err_persist = tracker.record_note(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc-ro-deny",
            "title": "mcp__nulz__write_rom_table",
            "status": "failed",
            "error": "read-only blocked",
        }
    )
    assert err_rec is not None and err_persist is True
    assert err_rec.status == "error"
    assert "read-only blocked" in err_rec.error

    # 3. Approved ACP permission that never emits on_tool_note flushes via finalize_pending.
    tracker.on_permission_approved(
        ToolPermissionRequest(
            tool_name="ecal_bootstrap",
            server_name="engine-calibration-kb",
            is_mcp=True,
            tool_call_id="tc-no-note",
        )
    )
    tracker.on_permission_approved(
        ToolPermissionRequest(tool_name="bash", kind="execute", title="echo hi")
    )
    fallback_recs = tracker.finalize_pending(stopped=False)
    assert [r.tool for r in fallback_recs] == ["engine-calibration-kb/ecal_bootstrap", "bash"]
    assert all(r.status == "done" and r.result_preview == "" for r in fallback_recs)

    # 4. Non-ACP engine (Codex) persists approved tool permissions immediately without boilerplate.
    ctrl = DashboardController(settings_path=tmp_path / "codex_perm_settings.json")
    ctrl.store_settings(agent=AgentSettings(engine="codex", cli_tool_policy="read_only"))
    bridge = HeadlessWorkbenchBridge(ctrl)
    server = DashboardMcpServer(
        bridge,
        auth=AuthStore(config_dir=tmp_path / "codex_perm_cfg"),
        port=0,
        write_runtime_file=False,
        auto_register_repo_proxies=False,
    )
    server.start()
    store = SessionStore(tmp_path / "codex_perm_sessions")

    class _FakeCodexEngine:
        engine_name = "codex"

        def list_models(self, config: EngineConfig) -> ModelCatalog:
            return ModelCatalog(
                engine="codex", models=(ModelOption("m1", "M1"),), default_model="m1"
            )

        def run_turn(
            self,
            config: EngineConfig,
            request: EngineTurnRequest,
            callbacks: EngineTurnCallbacks | None = None,
        ) -> EngineTurnResult:
            assert request.on_permission_request is not None
            dec = request.on_permission_request(
                parse_tool_permission_request(
                    kind="execute",
                    title="pytest -q\necho done",
                    raw_input={"command": "pytest -q"},
                )
            )
            assert dec.allowed is True
            return EngineTurnResult(text="Codex finished.", thread_id="codex-thr-1")

        def compact(self, config: EngineConfig, **kwargs: Any) -> Any:
            raise NotImplementedError

        def cancel(self) -> None:
            return None

        def close(self) -> None:
            return None

    agent = ChatAgent(server, store=store, engine_factory=lambda _n: _FakeCodexEngine())
    agent.set_interactive_permissions(True)
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    try:
        worker = threading.Thread(
            target=lambda: agent.send_message("Run tests", blocking=True),
            daemon=True,
        )
        worker.start()
        deadline = time.monotonic() + 5.0
        rid = None
        while time.monotonic() < deadline:
            asked = [e for e in events if e.kind == "permission_asked"]
            if asked:
                rid = asked[0].payload["request_id"]
                break
            time.sleep(0.01)
        assert rid is not None
        assert agent.submit_tool_permission(rid, "allow_all_session") is True
        worker.join(timeout=5.0)

        chat_doc = json.loads(
            (store.session_dir(agent.active_session_id) / "chat.json").read_text(encoding="utf-8")
        )
        assistant_msgs = [m for m in chat_doc["messages"] if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        acts = assistant_msgs[0]["tool_activities"]
        assert len(acts) == 1
        assert acts[0]["tool"] == "run_command"
        assert "\n" not in acts[0]["label"]
        assert acts[0]["status"] == "done"
        assert acts[0]["result_preview"] == ""
    finally:
        agent.close()
        server.stop()
        ctrl.close()


def test_acp_engine_closed_guard_stale_handler_cleanup_and_timeout_recycle(
    tmp_path: Path,
) -> None:
    """Closed AcpEngine refuses spawn; stale handlers reject late prompts; idle timeout recycles."""
    script = tmp_path / "fake_acp_lifecycle.py"
    script.write_text(
        """import json, os, sys, time

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    msg = json.loads(raw)
    mid, method = msg.get("id"), msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "lc-1", "configOptions": []}})
    elif method == "session/load":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": params.get("sessionId")}})
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}})
    elif method == "session/prompt":
        text = params["prompt"][0]["text"]
        if "HANG_IDLE" in text:
            time.sleep(30.0)
        payload = json.dumps({"pid": os.getpid()})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": params.get("sessionId"),
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": payload},
            },
        }})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )

    cfg = EngineConfig(engine="antigravity", binary_override=str(script), cwd=tmp_path)
    eng = AcpEngine("antigravity")
    try:
        r1 = eng.run_turn(cfg, EngineTurnRequest(prompt="ok"))
        pid1 = json.loads(r1.text)["pid"]
        assert eng._rpc is not None
        # Handlers are cleared/stubbed after run_turn finishes.
        assert eng._rpc._on_notification is None
        assert eng._rpc._on_server_request is not None
        stale_reply = eng._rpc._on_server_request("session/request_permission", {})
        assert stale_reply == {"outcome": {"outcome": "cancelled"}}

        # Idle timeout recycles the hung subprocess instead of retaining it in keepalive.
        with pytest.raises(EngineError, match="idle timeout"):
            eng.run_turn(
                cfg,
                EngineTurnRequest(prompt="HANG_IDLE", thread_id=r1.thread_id, idle_timeout_s=0.2),
            )
        assert eng._rpc is None

        # Next turn spawns a fresh subprocess cleanly.
        r2 = eng.run_turn(cfg, EngineTurnRequest(prompt="recovered", thread_id=r1.thread_id))
        assert json.loads(r2.text)["pid"] != pid1
    finally:
        eng.close()

    # Concurrent close() while _ensure_client is initializing aborts without leaking a subprocess.
    slow_init = tmp_path / "fake_acp_slow_init.py"
    slow_init.write_text(
        """import json, sys, time
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("method") == "initialize":
        time.sleep(0.35)
        reply = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"protocolVersion": 1}}
        sys.stdout.write(json.dumps(reply) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )
    eng_race = AcpEngine("antigravity")
    race_cfg = EngineConfig(engine="antigravity", binary_override=str(slow_init), cwd=tmp_path)
    race_errors: list[Exception] = []

    def _run_slow_init() -> None:
        try:
            eng_race.run_turn(race_cfg, EngineTurnRequest(prompt="race"))
        except Exception as err:  # noqa: BLE001
            race_errors.append(err)

    t_init = threading.Thread(target=_run_slow_init, daemon=True)
    t_init.start()
    time.sleep(0.1)
    eng_race.close()
    t_init.join(timeout=5.0)
    assert not t_init.is_alive()
    assert len(race_errors) == 1
    assert isinstance(race_errors[0], EngineError)
    assert "closed" in str(race_errors[0]).lower()
    assert eng_race._rpc is None
