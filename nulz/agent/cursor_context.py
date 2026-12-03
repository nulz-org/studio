"""WAL-safe SQLite + pure-stdlib protobuf reader for Cursor agent store.db context usage."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any, Iterator

from tools.can_dashboard.agent.types import ContextUsage


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode one unsigned base-128 protobuf varint starting at ``pos``."""
    result = 0
    shift = 0
    end = len(buf)
    while pos < end and shift < 70:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise ValueError("truncated or malformed varint")


def iter_proto_fields(buf: bytes) -> Iterator[tuple[int, int, Any]]:
    """Iterate ``(field_number, wire_type, value)`` pairs from raw protobuf bytes."""
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            raise ValueError("invalid protobuf field number 0")
        if wire_type == 0:  # varint
            val, pos = _decode_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:  # 64-bit
            if pos + 8 > end:
                raise ValueError("truncated 64-bit field")
            yield field_num, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:  # length-delimited
            length, pos = _decode_varint(buf, pos)
            if pos + length > end:
                raise ValueError("truncated length-delimited field")
            yield field_num, wire_type, buf[pos : pos + length]
            pos += length
        elif wire_type == 5:  # 32-bit
            if pos + 4 > end:
                raise ValueError("truncated 32-bit field")
            yield field_num, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire_type}")


def decode_token_details_proto(blob: bytes) -> dict[str, int] | None:
    """Extract token usage counts from a protobuf-encoded Cursor token_details message.

    Handles both direct ``token_details`` messages (fields 1=input, 2=output,
    3=cached, 4=context_window / total) and outer wrapper blobs embedding a
    JSON or nested protobuf payload.
    """
    if not blob:
        return None
    # Fast path: JSON blob
    stripped = blob.lstrip()
    if stripped.startswith(b"{"):
        try:
            doc = json.loads(blob.decode("utf-8", errors="ignore"))
            if isinstance(doc, dict):
                return _extract_usage_from_json(doc)
        except ValueError:
            pass

    # Protobuf path: recursively inspect length-delimited submessages
    def _walk(data: bytes, depth: int = 0) -> dict[str, int] | None:
        if depth > 4 or not data:
            return None
        varints: dict[int, int] = {}
        nested: list[bytes] = []
        try:
            for fnum, wtype, val in iter_proto_fields(data):
                if wtype == 0 and isinstance(val, int):
                    varints[fnum] = val
                elif wtype == 2 and isinstance(val, (bytes, bytearray)):
                    raw_b = bytes(val)
                    if raw_b.lstrip().startswith(b"{"):
                        try:
                            doc = json.loads(raw_b.decode("utf-8", errors="ignore"))
                            found = _extract_usage_from_json(doc)
                            if found:
                                return found
                        except ValueError:
                            pass
                    nested.append(raw_b)
        except ValueError:
            return None
        for sub in nested:
            found = _walk(sub, depth + 1)
            if found:
                return found
        # Heuristic match for TokenDetails(input=1, output=2, cached=3, window=4)
        if 1 in varints and (2 in varints or 4 in varints):
            inp = varints.get(1, 0)
            out = varints.get(2, 0)
            cached = varints.get(3, 0)
            window = varints.get(4, 0)
            if 0 < inp + out + cached <= 10_000_000:
                return {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "cached_tokens": cached,
                    "window_tokens": window,
                }
        return None

    return _walk(blob)


def _extract_usage_from_json(doc: Any) -> dict[str, int] | None:
    if not isinstance(doc, dict):
        return None
    for key in ("token_details", "tokenDetails", "usage", "tokenUsage"):
        sub = doc.get(key)
        if isinstance(sub, dict):
            found = _extract_usage_from_json(sub)
            if found:
                return found
    inp = doc.get("inputTokens", doc.get("input_tokens", doc.get("promptTokens")))
    out = doc.get("outputTokens", doc.get("output_tokens", doc.get("completionTokens")))
    cached = doc.get("cachedTokens", doc.get("cached_tokens", doc.get("cacheReadTokens", 0)))
    window = doc.get("contextWindow", doc.get("context_window", doc.get("maxTokens", 0)))
    total = doc.get("totalTokens", doc.get("total_tokens"))
    if inp is not None or total is not None:
        i_val = int(inp or 0)
        o_val = int(out or 0)
        c_val = int(cached or 0)
        t_val = int(total) if total is not None else (i_val + o_val + c_val)
        return {
            "input_tokens": i_val,
            "output_tokens": o_val,
            "cached_tokens": c_val,
            "used_tokens": t_val,
            "window_tokens": int(window or 0),
        }
    return None


def find_cursor_store_db(
    session_id: str, *, base_dir: Path | None = None
) -> Path | None:
    """Locate Cursor agent's ``store.db`` for ``session_id``."""
    roots = [base_dir] if base_dir is not None else [
        Path.home() / ".cursor" / "chats",
        Path.home() / ".cursor" / "agent",
    ]
    for root in roots:
        if root is None or not root.is_dir():
            continue
        direct = root / session_id / "store.db"
        if direct.is_file():
            return direct
        for candidate in root.glob(f"*/{session_id}/store.db"):
            if candidate.is_file():
                return candidate
    return None


def _open_readonly_sqlite(db_path: Path) -> tuple[sqlite3.Connection, tempfile.TemporaryDirectory[str] | None]:
    """Open ``db_path`` read-only, falling back to a WAL-safe snapshot copy if locked."""
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro&immutable=0"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        return conn, None
    except sqlite3.Error:
        tmp = tempfile.TemporaryDirectory(prefix="vq-cursor-db-")
        dst = Path(tmp.name) / "store.db"
        shutil.copy2(db_path, dst)
        for suffix in ("-wal", "-shm"):
            side = db_path.with_name(db_path.name + suffix)
            if side.is_file():
                shutil.copy2(side, Path(tmp.name) / side.name)
        conn = sqlite3.connect(f"file:{dst.as_posix()}?mode=ro", uri=True, timeout=1.0)
        return conn, tmp


def read_cursor_context_usage(
    db_path: Path,
    *,
    default_window: int = 200_000,
) -> ContextUsage | None:
    """Read the latest context token usage from a Cursor ``store.db`` SQLite file."""
    if not db_path.is_file():
        return None
    conn: sqlite3.Connection | None = None
    tmp: tempfile.TemporaryDirectory[str] | None = None
    try:
        conn, tmp = _open_readonly_sqlite(db_path)
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        latest: dict[str, int] | None = None
        for table in ("blobs", "meta", "messages"):
            if table not in tables:
                continue
            cols = [
                row[1]
                for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            ]
            data_col = next((c for c in ("data", "value", "payload", "blob") if c in cols), None)
            if data_col is None:
                continue
            rows = conn.execute(
                f'SELECT "{data_col}" FROM "{table}" ORDER BY rowid DESC LIMIT 64'
            ).fetchall()
            for (raw,) in rows:
                if isinstance(raw, memoryview):
                    raw = bytes(raw)
                elif isinstance(raw, str):
                    raw = raw.encode("utf-8", errors="ignore")
                if not isinstance(raw, bytes):
                    continue
                parsed = decode_token_details_proto(raw)
                if parsed:
                    latest = parsed
                    break
            if latest:
                break
        if not latest:
            return None
        inp = latest.get("input_tokens", 0)
        out = latest.get("output_tokens", 0)
        cached = latest.get("cached_tokens", 0)
        used = latest.get("used_tokens", inp + out + cached)
        window = latest.get("window_tokens") or default_window
        return ContextUsage(
            used_tokens=used,
            window_tokens=window,
            input_tokens=inp,
            output_tokens=out,
            cached_tokens=cached,
            source="cursor_store_db",
        )
    except (sqlite3.Error, OSError):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if tmp is not None:
            try:
                tmp.cleanup()
            except OSError:
                pass
