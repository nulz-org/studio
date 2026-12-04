"""Optional read-only MCP proxy servers for repository KB and CONSULT-III Plus tools.

Mounted separately at ``/agent-mcp/vq_kb`` and ``/agent-mcp/vq_consult`` when the
dashboard runs inside a repository checkout (or ``agent.repo_root`` is configured).
Write commands such as ``kb_apply`` are strictly excluded.
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable, Sequence

from tools.can_dashboard.mcp.errors import McpToolError, ValidationError
from tools.can_dashboard.mcp.protocol import McpProtocolHandler, ToolRegistry, ToolSpec

CommandRunner = Callable[[Sequence[str], Path, float], tuple[int, str, str]]

# Explicitly allow-listed read-only KB subcommands (excludes `apply` and all writers).
READ_ONLY_KB_COMMANDS: tuple[str, ...] = (
    "brief",
    "coverage",
    "show",
    "at",
    "where",
    "impact",
    "path",
    "find",
    "gaps",
    "code",
    "suggest",
    "log",
)

# Explicitly allow-listed read-only CONSULT-III Plus query subcommands.
READ_ONLY_CONSULT_COMMANDS: tuple[str, ...] = (
    "did",
    "monitor",
    "dtc",
    "atws",
    "repro",
    "vehicle",
)

MAX_PROXY_OUTPUT_CHARS = 64_000


def _default_runner(
    cmd: Sequence[str], cwd: Path, timeout_s: float
) -> tuple[int, str, str]:
    extra: dict[str, object] = {}
    if sys.platform == "win32":
        from tools.can_dashboard.agent.cli_discovery import win32_no_window_kwargs

        extra.update(win32_no_window_kwargs())
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        **extra,  # type: ignore[arg-type]
    )
    return proc.returncode, proc.stdout, proc.stderr


def _trim_output(text: str) -> str:
    if len(text) <= MAX_PROXY_OUTPUT_CHARS:
        return text
    return (
        text[:MAX_PROXY_OUTPUT_CHARS]
        + f"\n... <truncated {len(text) - MAX_PROXY_OUTPUT_CHARS} chars>"
    )


def detect_repo_root(configured: str = "") -> Path | None:
    """Resolve the repository root from explicit config or by walking up from this file."""
    candidates: list[Path] = []
    if configured.strip():
        candidates.append(Path(configured).expanduser().resolve())
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidates.append(parent)
    for root in candidates:
        if (root / "tools" / "kb").is_dir() or (root / "tools" / "consult_kb.py").is_file():
            return root
    return None


def _run_proxy_command(
    runner: CommandRunner,
    cmd: list[str],
    repo_root: Path,
    *,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    try:
        code, stdout, stderr = runner(cmd, repo_root, timeout_s)
    except subprocess.TimeoutExpired as error:
        raise McpToolError(
            f"Repository query timed out after {timeout_s:.0f}s "
            "(the KB index may be synchronizing under .kb/lock)."
        ) from error
    except OSError as error:
        raise McpToolError(f"Failed to launch repository query: {error}") from error
    if code != 0:
        detail = (stderr or stdout).strip() or f"exit code {code}"
        raise McpToolError(f"Repository query failed ({code}): {detail[:600]}")
    return {
        "ok": True,
        "output": _trim_output(stdout.strip()),
        "stderr": _trim_output(stderr.strip()) if stderr.strip() else "",
    }


def _resolve_repo_kb_cmd(repo_root: Path, subcmd: str, argv: list[str]) -> list[str]:
    """Resolve an executable invocation for the workspace ``kb`` CLI."""
    if sys.platform == "win32":
        venv_kb = repo_root / ".venv" / "Scripts" / "kb.exe"
        venv_py = repo_root / ".venv" / "Scripts" / "python.exe"
    else:
        venv_kb = repo_root / ".venv" / "bin" / "kb"
        venv_py = repo_root / ".venv" / "bin" / "python"
    if venv_kb.is_file():
        return [str(venv_kb), subcmd, *argv]
    if venv_py.is_file():
        return [str(venv_py), "-c", "import sys; from kb.cli import main; raise SystemExit(main(sys.argv[1:]))", subcmd, *argv]
    uv_bin = shutil.which("uv")
    if uv_bin:
        return [uv_bin, "run", "kb", subcmd, *argv]
    return [sys.executable, "-c", "import sys; from kb.cli import main; raise SystemExit(main(sys.argv[1:]))", subcmd, *argv]


def _resolve_repo_python(repo_root: Path) -> str:
    """Resolve a Python interpreter for repository scripts (safe in frozen .app bundles)."""
    venv_py = (
        repo_root / ".venv" / "Scripts" / "python.exe"
        if sys.platform == "win32"
        else repo_root / ".venv" / "bin" / "python"
    )
    if venv_py.is_file():
        return str(venv_py)
    if not getattr(sys, "frozen", False):
        return sys.executable
    return shutil.which("python3") or shutil.which("python") or sys.executable


def build_vq_kb_handler(
    repo_root: Path,
    *,
    runner: CommandRunner | None = None,
) -> McpProtocolHandler | None:
    """Build a strictly read-only MCP protocol handler wrapping ``tools.kb`` CLI commands."""
    if not (repo_root / "tools" / "kb").is_dir():
        return None
    exec_runner = runner or _default_runner
    registry = ToolRegistry()

    def _run_kb(subcmd: str, argv: list[str]) -> dict[str, Any]:
        if subcmd not in READ_ONLY_KB_COMMANDS:
            raise ValidationError(f"KB command {subcmd!r} is not permitted in read-only proxy.")
        cmd = _resolve_repo_kb_cmd(repo_root, subcmd, argv)
        return _run_proxy_command(exec_runner, cmd, repo_root, timeout_s=90.0)

    def _kb_brief(_args: dict[str, Any]) -> dict[str, Any]:
        return _run_kb("brief", [])

    def _kb_show(args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "")).strip()
        if not target:
            raise ValidationError("target is required.")
        return _run_kb("show", [target])

    def _kb_at(args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "")).strip()
        if not target:
            raise ValidationError("target is required (e.g. '7mfk:0003c3ac').")
        return _run_kb("at", [target])

    def _kb_where(args: dict[str, Any]) -> dict[str, Any]:
        meaning = str(args.get("meaning", "")).strip()
        if not meaning:
            raise ValidationError("meaning is required.")
        return _run_kb("where", [meaning])

    def _kb_find(args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValidationError("query is required.")
        return _run_kb("find", query.split())

    def _kb_impact(args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "")).strip()
        if not target:
            raise ValidationError("target is required.")
        return _run_kb("impact", [target])

    def _kb_path(args: dict[str, Any]) -> dict[str, Any]:
        src = str(args.get("source", "")).strip()
        dst = str(args.get("target", "")).strip()
        if not src or not dst:
            raise ValidationError("source and target are required.")
        return _run_kb("path", [src, dst])

    def _kb_code(args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "")).strip()
        if not target:
            raise ValidationError("target is required.")
        return _run_kb("code", [target])

    def _kb_gaps(args: dict[str, Any]) -> dict[str, Any]:
        argv: list[str] = []
        if args.get("feature"):
            argv.extend(["--feature", str(args["feature"]).strip()])
        if args.get("layout"):
            argv.extend(["--layout", str(args["layout"]).strip()])
        return _run_kb("gaps", argv)

    def _kb_suggest(args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "")).strip()
        layout = str(args.get("layout", "")).strip()
        if not target or not layout:
            raise ValidationError("target and layout are required.")
        return _run_kb("suggest", [target, "--layout", layout])

    def _kb_log(args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "")).strip()
        if not target:
            raise ValidationError("target is required.")
        return _run_kb("log", [target])

    specs = (
        ("kb_brief", "Show summary of the ECU knowledge base.", {"type": "object", "properties": {}}, _kb_brief),
        ("kb_show", "Show reviewed facts for a symbol, function, or table.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, _kb_show),
        ("kb_at", "Resolve what lives at a layout:address.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, _kb_at),
        ("kb_where", "Locate a semantic meaning across ROM layouts.", {"type": "object", "required": ["meaning"], "properties": {"meaning": {"type": "string"}}}, _kb_where),
        ("kb_find", "Search KB entities by keywords.", {"type": "object", "required": ["query"], "properties": {"query": {"type": "string"}}}, _kb_find),
        ("kb_impact", "Show downstream code/tables depending on a target.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, _kb_impact),
        ("kb_path", "Find call/data path between two symbols.", {"type": "object", "required": ["source", "target"], "properties": {"source": {"type": "string"}, "target": {"type": "string"}}}, _kb_path),
        ("kb_code", "Read disassembly/code for a function.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, _kb_code),
        ("kb_gaps", "List missing feature/layout coverage.", {"type": "object", "properties": {"feature": {"type": "string"}, "layout": {"type": "string"}}}, _kb_gaps),
        ("kb_suggest", "Suggest homologous candidates on another layout.", {"type": "object", "required": ["target", "layout"], "properties": {"target": {"type": "string"}, "layout": {"type": "string"}}}, _kb_suggest),
        ("kb_log", "Show correction history of a KB entity.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, _kb_log),
    )
    for name, desc, schema, fn in specs:
        registry.register(
            ToolSpec(
                name=name,
                description=desc,
                input_schema=schema,
                handler=fn,
                read_only=True,
            )
        )
    return McpProtocolHandler(
        registry,
        server_name="vq_kb",
        instructions="Read-only ECU firmware knowledge base proxy (tools.kb).",
    )


def build_vq_consult_handler(
    repo_root: Path,
    *,
    runner: CommandRunner | None = None,
) -> McpProtocolHandler | None:
    """Build a strictly read-only MCP protocol handler wrapping ``tools/consult_kb.py``."""
    script = repo_root / "tools" / "consult_kb.py"
    if not script.is_file():
        return None
    exec_runner = runner or _default_runner
    registry = ToolRegistry()

    def _run_consult(subcmd: str, argv: list[str]) -> dict[str, Any]:
        if subcmd not in READ_ONLY_CONSULT_COMMANDS:
            raise ValidationError(f"CONSULT command {subcmd!r} is not permitted.")
        cmd = [_resolve_repo_python(repo_root), str(script), subcmd, *argv]
        return _run_proxy_command(exec_runner, cmd, repo_root)

    def _build_query_handler(subcmd: str):
        def _handler(args: dict[str, Any]) -> dict[str, Any]:
            argv: list[str] = []
            query = str(args.get("query", "")).strip()
            if subcmd == "vehicle" and not query:
                raise ValidationError(
                    "query is required for consult_vehicle (e.g. 'V36', 'VQ25HR', 'G37')."
                )
            if query:
                argv.append(query)
            if args.get("family") is not None:
                argv.extend(["--family", str(args["family"])])
            elif subcmd in {"did", "monitor", "dtc", "atws"}:
                argv.extend(["--family", "1"])
            if args.get("ev") is not None:
                argv.extend(["--ev", str(args["ev"])])
            if args.get("limit") is not None:
                argv.extend(["--limit", str(int(args["limit"]))])
            return _run_consult(subcmd, argv)

        return _handler

    consult_specs = (
        ("consult_did", "Lookup SID 0x22 DID definitions, scalings, and units in CONSULT-III Plus KB."),
        ("consult_monitor", "Search CONSULT-III Plus Data Monitor items."),
        ("consult_dtc", "Lookup DTC codes and descriptions in CONSULT-III Plus KB."),
        ("consult_atws", "Lookup Active Tests and Work Supports in CONSULT-III Plus KB."),
        ("consult_repro", "Lookup factory ECU reprogramming calibration chains."),
        ("consult_vehicle", "Search vehicle/engine variant identifiers in CONSULT-III Plus KB."),
    )
    for tool_name, desc in consult_specs:
        subcmd = tool_name.removeprefix("consult_")
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "family": {"type": ["integer", "string"]},
                "ev": {"type": ["integer", "string"]},
                "limit": {"type": "integer"},
            },
        }
        if subcmd == "vehicle":
            schema["required"] = ["query"]
        registry.register(
            ToolSpec(
                name=tool_name,
                description=desc,
                input_schema=schema,
                handler=_build_query_handler(subcmd),
                read_only=True,
            )
        )
    return McpProtocolHandler(
        registry,
        server_name="vq_consult",
        instructions="Read-only CONSULT-III Plus diagnostic reference proxy.",
    )


def build_optional_repo_servers(
    repo_root: Path | None,
    *,
    expose_vq_kb: bool = True,
    expose_vq_consult: bool = True,
    runner: CommandRunner | None = None,
) -> dict[str, McpProtocolHandler]:
    """Build available read-only repository MCP handlers for ``repo_root``."""
    if repo_root is None:
        return {}
    servers: dict[str, McpProtocolHandler] = {}
    if expose_vq_kb:
        kb_handler = build_vq_kb_handler(repo_root, runner=runner)
        if kb_handler is not None:
            servers["vq_kb"] = kb_handler
    if expose_vq_consult:
        consult_handler = build_vq_consult_handler(repo_root, runner=runner)
        if consult_handler is not None:
            servers["vq_consult"] = consult_handler
    return servers
