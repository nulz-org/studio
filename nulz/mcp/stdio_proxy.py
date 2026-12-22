"""Lightweight --mcp-stdio JSON-RPC proxy forwarding to the running HTTP MCP server."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from typing import TYPE_CHECKING, TextIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from nulz import PRODUCT_NAME
from nulz.mcp.grants import (
    MCP_TOKEN_ENV,
    MCP_URL_ENV,
    read_discovered_connection,
)
from nulz.mcp.protocol import SUPPORTED_PROTOCOL_VERSIONS

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

STDIO_CALL_TIMEOUT_SECONDS = 3600.0


def resolve_stdio_target(
    *,
    environ: Mapping[str, str] | None = None,
    config_dir: Path | None = None,
) -> tuple[str, str]:
    """Resolve (mcp_endpoint_url, bearer_token) from environment or runtime discovery files."""
    env = os.environ if environ is None else environ
    raw_url = env.get(MCP_URL_ENV, "").strip()
    raw_token = env.get(MCP_TOKEN_ENV, "").strip()
    if not raw_url or not raw_token:
        disc_url, disc_token = read_discovered_connection(config_dir=config_dir)
        if not raw_url and disc_url is not None:
            raw_url = disc_url
        if not raw_token and disc_token is not None:
            raw_token = disc_token
    if not raw_url:
        raise RuntimeError(
            f"{PRODUCT_NAME} MCP server is not running (no runtime file found and "
            f"{MCP_URL_ENV} is unset). Launch the dashboard first."
        )
    if not raw_token:
        raise RuntimeError(
            f"Missing MCP bearer token: set {MCP_TOKEN_ENV} or start the dashboard to "
            "initialize mcp-auth.json."
        )
    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError(f"Invalid dashboard MCP URL: {raw_url!r}")
    base = raw_url.rstrip("/")
    endpoint = base if base.endswith("/mcp") else f"{base}/mcp"
    return endpoint, raw_token


def _jsonrpc_error(ident: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def _error_for_request(message: object, code: int, detail: str) -> dict[str, object] | None:
    if isinstance(message, dict) and "id" not in message:
        return None
    ident = message.get("id") if isinstance(message, dict) else None
    return _jsonrpc_error(ident, code, detail)


def forward_jsonrpc_message(
    endpoint: str,
    token: str,
    message: object,
    *,
    timeout_s: float = STDIO_CALL_TIMEOUT_SECONDS,
) -> object:
    """Forward one JSON-RPC message (or batch) to the running HTTP /mcp endpoint."""
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid dashboard MCP URL: {endpoint!r}")
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = Request(  # noqa: S310
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "MCP-Protocol-Version": SUPPORTED_PROTOCOL_VERSIONS[0],
        },
    )
    try:
        with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            if resp.status in {202, 204}:
                return None
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw.strip() else None
    except HTTPError as error:
        detail = ""
        with contextlib.suppress(Exception):
            detail = error.read().decode("utf-8", errors="replace").strip()
        return _error_for_request(
            message, -32000, f"Dashboard MCP HTTP {error.code}: {detail or error.reason}"
        )
    except URLError as error:
        return _error_for_request(
            message,
            -32001,
            f"Cannot connect to running {PRODUCT_NAME} MCP server at {endpoint}: {error.reason}",
        )


def serve_stdio_proxy(
    source: TextIO,
    sink: TextIO,
    *,
    endpoint: str,
    token: str,
    timeout_s: float = STDIO_CALL_TIMEOUT_SECONDS,
) -> int:
    """Read newline-delimited JSON-RPC messages from ``source`` and write responses to ``sink``."""
    for line in source:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            resp: object = _jsonrpc_error(None, -32700, "Parse error")
        else:
            resp = forward_jsonrpc_message(endpoint, token, message, timeout_s=timeout_s)
        if resp is not None:
            sink.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n")
            sink.flush()
    return 0


def run_stdio_proxy(
    *,
    environ: Mapping[str, str] | None = None,
    config_dir: Path | None = None,
) -> int:
    """Entry point for ``--mcp-stdio``: isolate stdout for JSON-RPC and proxy stdin/stdout."""
    endpoint, token = resolve_stdio_target(environ=environ, config_dir=config_dir)
    sink = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    sys.stdout.flush()
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    try:
        return serve_stdio_proxy(
            io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8"),
            sink,
            endpoint=endpoint,
            token=token,
        )
    finally:
        sink.close()
