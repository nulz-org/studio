"""Live end-to-end /selfcheck runner for MCP HTTP, stdio proxy, plugin servers, and CLI engine."""

from __future__ import annotations

from dataclasses import dataclass
import json
import time
from typing import Any, Callable
from urllib.request import Request, urlopen

from nulz.agent.engine import (
    AgentEngine,
    EngineConfig,
    EngineError,
    EngineTurnRequest,
    McpServerEndpoint,
)
from nulz.brand import MCP_DASHBOARD_SERVER_NAME
from nulz.mcp.server import DashboardMcpServer


@dataclass(frozen=True)
class SelfCheckStep:
    name: str
    ok: bool
    detail: str
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True)
class SelfCheckReport:
    ok: bool
    full: bool
    steps: tuple[SelfCheckStep, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "full": self.full,
            "steps": [s.to_dict() for s in self.steps],
        }

    def to_markdown(self) -> str:
        header = (
            f"### Self-Check ({'full' if self.full else 'quick'}): "
            f"{'PASS' if self.ok else 'FAIL'}"
        )
        lines = [header, ""]
        for step in self.steps:
            badge = "PASS" if step.ok else "FAIL"
            lines.append(f"- **{badge}** `{step.name}` ({step.duration_ms} ms): {step.detail}")
        return "\n".join(lines)


def _post_json(url: str, token: str, payload: dict[str, Any], timeout_s: float = 10.0) -> dict[str, Any]:
    req = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_selfcheck(
    server: DashboardMcpServer,
    *,
    engine: AgentEngine | None = None,
    engine_config: EngineConfig | None = None,
    full: bool = False,
    mcp_endpoints_factory: Callable[[str], tuple[McpServerEndpoint, ...]] | None = None,
) -> SelfCheckReport:
    """Execute live verification of MCP server, optional plugin MCP servers, and CLI engine."""
    steps: list[SelfCheckStep] = []

    def _record(name: str, fn: Callable[[], tuple[bool, str]]) -> bool:
        t0 = time.monotonic()
        try:
            ok, detail = fn()
        except Exception as error:
            ok, detail = False, f"{type(error).__name__}: {error}"
        elapsed = int((time.monotonic() - t0) * 1000)
        steps.append(SelfCheckStep(name=name, ok=ok, detail=detail, duration_ms=elapsed))
        return ok

    # 1. HTTP MCP server check
    base_url = server.base_url
    if not server.running or not base_url:
        steps.append(
            SelfCheckStep(
                name="mcp_http",
                ok=False,
                detail="Local MCP server is not running.",
            )
        )
        return SelfCheckReport(ok=False, full=full, steps=tuple(steps))

    def _check_http() -> tuple[bool, str]:
        init = _post_json(
            f"{base_url}/mcp",
            server.auth.token,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "selfcheck", "version": "1"}},
            },
        )
        if "result" not in init:
            return False, f"initialize failed: {init}"
        tools = _post_json(
            f"{base_url}/mcp",
            server.auth.token,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        count = len((tools.get("result") or {}).get("tools") or ())
        state = _post_json(
            f"{base_url}/mcp",
            server.auth.token,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_dashboard_state", "arguments": {"section": "summary"}},
            },
        )
        if (state.get("result") or {}).get("isError"):
            return False, f"get_dashboard_state returned error: {state}"
        return True, f"HTTP /mcp healthy ({count} tools registered)."

    _record("mcp_http", _check_http)

    # 2. Optional read-only plugin MCP servers check
    extra_names = server.available_extra_servers()
    if extra_names:
        def _check_extras() -> tuple[bool, str]:
            grant = server.grants.issue_connection("selfcheck-extra")
            deactivate = grant.activate(read_only=True)
            try:
                summaries: list[str] = []
                for name in extra_names:
                    resp = _post_json(
                        f"{base_url}/agent-mcp/{name}",
                        grant.token,
                        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    )
                    tcount = len((resp.get("result") or {}).get("tools") or ())
                    summaries.append(f"{name}={tcount} tools")
                return True, ", ".join(summaries)
            finally:
                deactivate()
                grant.revoke()

        _record("plugin_mcp_servers", _check_extras)

    # 3. CLI engine model discovery & isolated read-only turn
    if engine is not None and engine_config is not None:
        def _check_models() -> tuple[bool, str]:
            cat = engine.list_models(engine_config)
            if cat.error:
                return False, cat.error
            return True, f"{cat.engine}: {len(cat.models)} model(s) (default={cat.default_model or 'none'})."

        models_ok = _record("cli_models", _check_models)
        isolated_thread: list[str | None] = [None]
        if models_ok:
            grant = server.grants.issue_connection("selfcheck-agent")
            deactivate = grant.activate(read_only=True)
            try:
                endpoints = (
                    mcp_endpoints_factory(grant.token)
                    if mcp_endpoints_factory is not None
                    else (
                        McpServerEndpoint(
                            name=MCP_DASHBOARD_SERVER_NAME,
                            url=f"{base_url}/agent-mcp/dashboard",
                            bearer_token=grant.token,
                            read_only=True,
                        ),
                    )
                )

                def _check_turn() -> tuple[bool, str]:
                    res = engine.run_turn(
                        engine_config,
                        EngineTurnRequest(
                            prompt="Self-check: call get_dashboard_state(section='summary') and reply with a concise one-line status.",
                            system_prompt=(
                                "You are running a quick read-only dashboard self-check. "
                                "Call get_dashboard_state via MCP and reply with a single short status line."
                            ),
                            thread_id=None,
                            mcp_servers=endpoints,
                            known_mcp_tools=server.all_tool_names(),
                            read_only=True,
                            idle_timeout_s=60.0,
                        ),
                    )
                    isolated_thread[0] = res.thread_id
                    if res.stopped or not res.text.strip():
                        return (
                            False,
                            f"Agent returned empty or stopped reply (stopped={res.stopped}, text_len={len(res.text)}).",
                        )
                    return True, f"Read-only turn succeeded ({len(res.text)} chars)."

                turn_ok = _record("cli_readonly_turn", _check_turn)
                if full and turn_ok and isolated_thread[0]:
                    def _check_compact() -> tuple[bool, str]:
                        comp = engine.compact(
                            engine_config,
                            thread_id=isolated_thread[0],
                            mcp_servers=endpoints,
                        )
                        return comp.ok, comp.detail or "Compaction finished."

                    _record("cli_compact", _check_compact)
            finally:
                deactivate()
                grant.revoke()
    else:
        steps.append(
            SelfCheckStep(
                name="cli_engine",
                ok=True,
                detail="No CLI engine configured yet (skipped CLI checks).",
            )
        )

    all_ok = all(step.ok for step in steps)
    return SelfCheckReport(ok=all_ok, full=full, steps=tuple(steps))
