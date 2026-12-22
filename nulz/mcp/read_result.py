"""Immutable paginated JSON snapshot cache for large MCP tool responses."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import TYPE_CHECKING

from nulz.mcp.errors import ConflictError, ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable

READ_RESULT_LIMIT = 20_000
DEFAULT_TTL_SECONDS = 600.0
DEFAULT_MAX_CHARACTERS = 20_000_000
DEFAULT_MAX_SNAPSHOTS = 16


def read_page_schema_properties() -> dict[str, object]:
    """Return JSON Schema properties for optional paginated snapshot reading."""
    return {
        "offset": {
            "type": "integer",
            "minimum": 0,
            "description": "Character offset into the JSON snapshot.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": READ_RESULT_LIMIT,
            "description": (
                f"Page size in JSON characters (default and maximum {READ_RESULT_LIMIT})."
            ),
        },
        "expected_revision": {
            "type": "string",
            "minLength": 1,
            "description": (
                "SHA-256 snapshot revision returned by the previous page for consistent reading."
            ),
        },
    }


def extract_read_page(arguments: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    """Split pagination fields from tool filter arguments."""
    page: dict[str, object] = {}
    rest: dict[str, object] = {}
    for key, value in arguments.items():
        if key in {"offset", "limit", "expected_revision"}:
            if value is not None:
                page[key] = value
        else:
            rest[key] = value
    if "offset" in page:
        offset = page["offset"]
        if type(offset) is not int or offset < 0:
            raise ValidationError("offset must be a non-negative integer")
    if "limit" in page:
        limit = page["limit"]
        if type(limit) is not int or not 1 <= limit <= READ_RESULT_LIMIT:
            raise ValidationError(f"limit must be an integer in 1..{READ_RESULT_LIMIT}")
    if "expected_revision" in page:
        rev = page["expected_revision"]
        if not isinstance(rev, str) or not rev.strip():
            raise ValidationError("expected_revision must be a non-empty string")
        page["expected_revision"] = rev.strip()
    return page, rest


class ReadResults:
    """Thread-safe bounded cache of immutable JSON snapshots with TTL."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_characters: int = DEFAULT_MAX_CHARACTERS,
        max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
    ) -> None:
        self._clock = clock
        self._ttl_seconds = float(ttl_seconds)
        self._max_characters = int(max_characters)
        self._max_snapshots = int(max_snapshots)
        self._lock = threading.Lock()
        self._snapshots: dict[str, tuple[str, str, float]] = {}
        self._characters = 0

    def _remove_locked(self, key: str) -> None:
        entry = self._snapshots.pop(key, None)
        if entry is not None:
            self._characters -= len(entry[0])

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (_, _, exp) in self._snapshots.items() if exp <= now]
        for key in expired:
            self._remove_locked(key)

    def _store_snapshot(
        self,
        snapshot_key: str,
        snapshot: tuple[str, str, float],
    ) -> None:
        text_len = len(snapshot[0])
        with self._lock:
            self._prune_locked(self._clock())
            self._remove_locked(snapshot_key)
            while self._snapshots and (
                self._characters + text_len > self._max_characters
                or len(self._snapshots) >= self._max_snapshots
            ):
                oldest_key = next(iter(self._snapshots))
                self._remove_locked(oldest_key)
            self._snapshots[snapshot_key] = snapshot
            self._characters += text_len

    def read(
        self,
        producer: Callable[[], object],
        page: dict[str, object],
        *,
        tool: str,
        args: dict[str, object],
    ) -> object:
        query_key = json.dumps([tool, args], sort_keys=True, separators=(",", ":"))
        raw_rev = page.get("expected_revision")
        expected_revision = raw_rev if isinstance(raw_rev, str) and raw_rev else None
        raw_offset = page.get("offset")
        offset = raw_offset if type(raw_offset) is int else None
        raw_limit = page.get("limit")
        limit = raw_limit if type(raw_limit) is int else None

        now = self._clock()
        snapshot: tuple[str, str, float] | None = None
        if expected_revision is not None:
            with self._lock:
                self._prune_locked(now)
                snapshot = self._snapshots.get(f"{query_key}:{expected_revision}")

        if snapshot is None:
            result = producer()
            text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            revision = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if expected_revision is not None and expected_revision != revision:
                raise ConflictError(
                    "Snapshot state changed; repeat the read starting from offset=0."
                )
            if offset is None and limit is None and len(text) <= READ_RESULT_LIMIT:
                return result
            if len(text) > self._max_characters:
                raise ConflictError(
                    "Response exceeds paginated snapshot capacity; narrow the filters or section."
                )
            snapshot = (text, revision, self._clock() + self._ttl_seconds)
            self._store_snapshot(f"{query_key}:{revision}", snapshot)

        text, revision, _expires_at = snapshot
        start = 0 if offset is None else offset
        size = READ_RESULT_LIMIT if limit is None else limit
        end = min(len(text), start + size)
        next_offset = end if end < len(text) else None
        payload: dict[str, object] = {
            "text": text[start:end],
            "total": len(text),
            "nextOffset": next_offset,
            "revision": revision,
        }
        if next_offset is not None:
            payload["next"] = {
                "tool": tool,
                "arguments": {
                    **args,
                    "offset": next_offset,
                    "limit": size,
                    "expected_revision": revision,
                },
            }
        return payload
