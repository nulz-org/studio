"""Live end-to-end /selfcheck runner for MCP HTTP, stdio proxy, plugin servers, and CLI engine."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.request import Request, urlopen

from nulz.agent.engine import (
    AgentEngine,
    EngineConfig,
    EngineTurnRequest,
    McpServerEndpoint,
)
from nulz.brand import MCP_DASHBOARD_SERVER_NAME

if TYPE_CHECKING:
    from collections.abc import Callable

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
            f"### Self-Check ({'full' if self.full else 'quick'}): {'PASS' if self.ok else 'FAIL'}"
        )
        lines = [header, ""]
        for step in self.steps:
            badge = "PASS" if step.ok else "FAIL"
            lines.append(f"- **{badge}** `{step.name}` ({step.duration_ms} ms): {step.detail}")
        return "\n".join(lines)


def _post_json(
    url: str,
    token: str,
    payload: dict[str, Any],
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    req = Request(  # noqa: S310
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _record_step(
    steps: list[SelfCheckStep],
    name: str,
    fn: Callable[[], tuple[bool, str]],
) -> bool:
    t0 = time.monotonic()
    try:
        ok, detail = fn()
    except Exception as error:  # noqa: BLE001
        ok, detail = False, f"{type(error).__name__}: {error}"
    elapsed = int((time.monotonic() - t0) * 1000)
    steps.append(SelfCheckStep(name=name, ok=ok, detail=detail, duration_ms=elapsed))
    return ok


def _check_mcp_http(server: DashboardMcpServer, base_url: str) -> tuple[bool, str]:
    init = _post_json(
        f"{base_url}/mcp",
        server.auth.token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "selfcheck", "version": "1"},
            },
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


def _check_plugin_mcp_servers(
    server: DashboardMcpServer,
    base_url: str,
    extra_names: tuple[str, ...],
) -> tuple[bool, str]:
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


def _is_cancelled(is_cancelled: Callable[[], bool] | None) -> bool:
    return is_cancelled is not None and is_cancelled()


def _abort_if_cancelled(
    steps: list[SelfCheckStep],
    step_name: str,
    is_cancelled: Callable[[], bool] | None,
) -> bool:
    if _is_cancelled(is_cancelled):
        steps.append(SelfCheckStep(name=step_name, ok=False, detail="Cancelled by operator."))
        return True
    return False


def _run_selfcheck_turn_and_compact(  # noqa: PLR0913
    steps: list[SelfCheckStep],
    server: DashboardMcpServer,
    engine: AgentEngine,
    engine_config: EngineConfig,
    endpoints: tuple[McpServerEndpoint, ...],
    *,
    full: bool,
    is_cancelled: Callable[[], bool] | None,
) -> None:
    isolated_thread: list[str | None] = [None]

    def _check_turn() -> tuple[bool, str]:
        res = engine.run_turn(
            engine_config,
            EngineTurnRequest(
                prompt=(
                    "Self-check: call get_dashboard_state(section='summary') and "
                    "reply with a concise one-line status."
                ),
                system_prompt=(
                    "You are running a quick read-only dashboard self-check. "
                    "Call get_dashboard_state via MCP and reply with a single short "
                    "status line."
                ),
                thread_id=None,
                mcp_servers=endpoints,
                known_mcp_tools=server.all_tool_names(),
                read_only=True,
                idle_timeout_s=60.0,
                is_cancelled=is_cancelled,
            ),
        )
        isolated_thread[0] = res.thread_id
        if res.stopped or not res.text.strip():
            detail = (
                f"Agent returned empty or stopped reply "
                f"(stopped={res.stopped}, text_len={len(res.text)})."
            )
            return False, detail
        return True, f"Read-only turn succeeded ({len(res.text)} chars)."

    turn_ok = _record_step(steps, "cli_readonly_turn", _check_turn)
    thr = isolated_thread[0]
    if not (full and turn_ok and thr is not None and thr):
        return
    if _abort_if_cancelled(steps, "cli_compact", is_cancelled):
        return

    def _check_compact() -> tuple[bool, str]:
        comp = engine.compact(
            engine_config,
            thread_id=thr,
            mcp_servers=endpoints,
            is_cancelled=is_cancelled,
        )
        return comp.ok, comp.detail or "Compaction finished."

    _record_step(steps, "cli_compact", _check_compact)


def _check_cli_engine(  # noqa: PLR0913
    steps: list[SelfCheckStep],
    server: DashboardMcpServer,
    base_url: str,
    engine: AgentEngine,
    engine_config: EngineConfig,
    *,
    full: bool,
    mcp_endpoints_factory: Callable[[str], tuple[McpServerEndpoint, ...]] | None,
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    if _abort_if_cancelled(steps, "cli_models", is_cancelled):
        return

    def _check_models() -> tuple[bool, str]:
        cat = engine.list_models(engine_config)
        if cat.error is not None and cat.error:
            return False, cat.error
        return (
            True,
            f"{cat.engine}: {len(cat.models)} model(s) (default={cat.default_model or 'none'}).",
        )

    if not _record_step(steps, "cli_models", _check_models):
        return
    if _abort_if_cancelled(steps, "cli_readonly_turn", is_cancelled):
        return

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
        _run_selfcheck_turn_and_compact(
            steps,
            server,
            engine,
            engine_config,
            endpoints,
            full=full,
            is_cancelled=is_cancelled,
        )
    finally:
        deactivate()
        grant.revoke()


def run_selfcheck(  # noqa: PLR0913
    server: DashboardMcpServer,
    *,
    engine: AgentEngine | None = None,
    engine_config: EngineConfig | None = None,
    full: bool = False,
    mcp_endpoints_factory: Callable[[str], tuple[McpServerEndpoint, ...]] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> SelfCheckReport:
    """Execute live verification of MCP server, optional plugin MCP servers, and CLI engine."""
    steps: list[SelfCheckStep] = []
    base_url = server.base_url
    if not server.running or base_url is None or not base_url:
        steps.append(
            SelfCheckStep(name="mcp_http", ok=False, detail="Local MCP server is not running.")
        )
        return SelfCheckReport(ok=False, full=full, steps=tuple(steps))

    _record_step(steps, "mcp_http", lambda: _check_mcp_http(server, base_url))

    extra_names = server.available_extra_servers()
    if extra_names:
        _record_step(
            steps,
            "plugin_mcp_servers",
            lambda: _check_plugin_mcp_servers(server, base_url, extra_names),
        )

    if engine is not None and engine_config is not None:
        _check_cli_engine(
            steps,
            server,
            base_url,
            engine,
            engine_config,
            full=full,
            mcp_endpoints_factory=mcp_endpoints_factory,
            is_cancelled=is_cancelled,
        )
    else:
        steps.append(
            SelfCheckStep(
                name="cli_engine",
                ok=True,
                detail="No CLI engine configured yet (skipped CLI checks).",
            )
        )

    return SelfCheckReport(ok=all(step.ok for step in steps), full=full, steps=tuple(steps))
