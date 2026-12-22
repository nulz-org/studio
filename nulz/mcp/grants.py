"""Bearer token persistence (0600), runtime discovery file, and scoped AgentGrants."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from nulz import PRODUCT_NAME, PRODUCT_SLUG
from nulz import settings as dashboard_settings

AUTH_FILE_NAME = "mcp-auth.json"
RUNTIME_FILE_NAME = "mcp-runtime.json"
MCP_URL_ENV = "NULZ_MCP_URL"
MCP_TOKEN_ENV = "NULZ_MCP_TOKEN"  # noqa: S105


def token_digest(token: str) -> bytes:
    """Return the SHA-256 digest of a bearer token for constant-time checks."""
    return hashlib.sha256(token.encode("utf-8")).digest()


def tokens_match(candidate: str, expected: str) -> bool:
    """Constant-time token comparison using SHA-256 digests."""
    if not candidate or not expected:
        return False
    return hmac.compare_digest(token_digest(candidate), token_digest(expected))


def generate_token() -> str:
    """Generate a 256-bit URL-safe bearer token."""
    return secrets.token_urlsafe(32)


def default_config_dir(
    product_name: str = PRODUCT_NAME,
    product_slug: str = PRODUCT_SLUG,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-user configuration directory holding MCP auth and runtime files."""
    settings_file = dashboard_settings.default_path(
        product_name,
        product_slug,
        platform=platform,
        environ=environ,
    )
    return Path(settings_file).parent


def _write_private_json(path: Path, payload: dict[str, object]) -> Path:
    """Write JSON atomically with owner-only permissions (0600 on POSIX)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        if sys.platform != "win32":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
        tmp_path.replace(path)
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                path.chmod(0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return path


class AuthStore:
    """Manage the persisted external MCP bearer token and runtime discovery file."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = default_config_dir() if config_dir is None else Path(config_dir)
        self.auth_path = self.config_dir / AUTH_FILE_NAME
        self.runtime_path = self.config_dir / RUNTIME_FILE_NAME
        self._lock = threading.Lock()
        self._token: str = self._load_or_create_token()

    def _load_or_create_token(self) -> str:
        try:
            doc: object = json.loads(self.auth_path.read_text(encoding="utf-8"))
            token = doc.get("token") if isinstance(doc, dict) else None
            if isinstance(token, str) and len(token.strip()) >= 16:
                return str(token).strip()
        except (OSError, ValueError, AttributeError):
            pass
        token = generate_token()
        _write_private_json(
            self.auth_path,
            {"version": 1, "token": token, "created_at": time.time()},
        )
        return token

    @property
    def token(self) -> str:
        with self._lock:
            return self._token

    def verify(self, candidate: str) -> bool:
        with self._lock:
            expected = self._token
        return tokens_match(candidate, expected)

    def rotate_token(self) -> str:
        new_token = generate_token()
        with self._lock:
            _write_private_json(
                self.auth_path,
                {"version": 1, "token": new_token, "rotated_at": time.time()},
            )
            self._token = new_token
        return new_token

    def write_runtime(self, *, url: str, version: str, pid: int | None = None) -> Path:
        return _write_private_json(
            self.runtime_path,
            {
                "version": version,
                "url": url,
                "pid": os.getpid() if pid is None else int(pid),
                "started_at": time.time(),
            },
        )

    def clear_runtime(self) -> None:
        with contextlib.suppress(OSError):
            self.runtime_path.unlink()


def read_discovered_connection(
    config_dir: Path | None = None,
) -> tuple[str | None, str | None]:
    """Read (url, token) from the per-user runtime and auth files if present."""
    base = default_config_dir() if config_dir is None else Path(config_dir)
    url: str | None = None
    token: str | None = None
    try:
        runtime_doc: object = json.loads((base / RUNTIME_FILE_NAME).read_text(encoding="utf-8"))
        raw_url = runtime_doc.get("url") if isinstance(runtime_doc, dict) else None
        if isinstance(raw_url, str) and raw_url.strip():
            url = str(raw_url).strip()
    except (OSError, ValueError, AttributeError):
        pass
    try:
        auth_doc: object = json.loads((base / AUTH_FILE_NAME).read_text(encoding="utf-8"))
        raw_token = auth_doc.get("token") if isinstance(auth_doc, dict) else None
        if isinstance(raw_token, str) and raw_token.strip():
            token = str(raw_token).strip()
    except (OSError, ValueError, AttributeError):
        pass
    return url, token


@dataclass(frozen=True)
class ToolActivity:
    """Structured tool invocation event emitted for embedded chat activity logs."""

    tool: str
    text: str
    status: Literal["ok", "error"]
    duration_ms: float
    input_json: str | None = None
    output_json: str | None = None


ActivityListener = Callable[[ToolActivity], None]


@dataclass(frozen=True)
class AgentGrant:
    """Active per-turn authorization context for an embedded chat agent."""

    session_id: str
    on_activity: ActivityListener
    read_only: bool = False


@dataclass
class _GrantEntry:
    session_id: str
    active: AgentGrant | None = None


class ConnectionGrant:
    """Per-session ephemeral token handle with turn-scoped activation."""

    def __init__(
        self,
        *,
        token: str,
        session_id: str,
        grants: AgentGrants,
        key_hex: str,
    ) -> None:
        self.token = token
        self.session_id = session_id
        self._grants = grants
        self._key_hex = key_hex

    def activate(
        self,
        *,
        on_activity: ActivityListener | None = None,
        read_only: bool = False,
    ) -> Callable[[], None]:
        return self._grants.activate_grant(
            self._key_hex,
            AgentGrant(
                session_id=self.session_id,
                on_activity=on_activity or (lambda _act: None),
                read_only=bool(read_only),
            ),
        )

    def revoke(self) -> None:
        self._grants.revoke_grant(self._key_hex)


class AgentGrants:
    """Registry of ephemeral session tokens for embedded agent MCP endpoints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _GrantEntry] = {}

    def issue_connection(self, session_id: str) -> ConnectionGrant:
        token = generate_token()
        key_hex = token_digest(token).hex()
        with self._lock:
            self._entries[key_hex] = _GrantEntry(session_id=session_id)
        return ConnectionGrant(
            token=token,
            session_id=session_id,
            grants=self,
            key_hex=key_hex,
        )

    def find(self, token: str) -> AgentGrant | None:
        if not token:
            return None
        key_hex = token_digest(token).hex()
        with self._lock:
            entry = self._entries.get(key_hex)
            if entry is None:
                return None
            if entry.active is not None:
                return entry.active
            return AgentGrant(
                session_id=entry.session_id,
                on_activity=lambda _act: None,
                read_only=True,
            )

    def is_active(self, token: str) -> bool:
        if not token:
            return False
        key_hex = token_digest(token).hex()
        with self._lock:
            entry = self._entries.get(key_hex)
            return entry is not None and entry.active is not None

    def activate_grant(self, key_hex: str, grant: AgentGrant) -> Callable[[], None]:
        with self._lock:
            entry = self._entries.get(key_hex)
            if entry is None:
                raise RuntimeError("Agent connection grant has been revoked")
            if entry.active is not None:
                raise RuntimeError("An agent turn is already active on this grant")
            entry.active = grant

        def _deactivate() -> None:
            with self._lock:
                current = self._entries.get(key_hex)
                if current is not None and current.active is grant:
                    current.active = None

        return _deactivate

    def revoke_grant(self, key_hex: str) -> None:
        with self._lock:
            self._entries.pop(key_hex, None)
