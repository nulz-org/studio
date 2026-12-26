"""Scrubbing, rate limiting, and crash-file helpers for anonymous analytics."""

from __future__ import annotations

import contextlib
import re
import threading
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

MAX_TEXT_LENGTH = 512
MAX_CRASH_TRACE_LENGTH = 4000
DEFAULT_MAX_EXCEPTIONS_PER_SESSION = 20
DEFAULT_DEDUP_WINDOW_SECONDS = 60.0

_WINDOWS_USER_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\/\s\"'<>|]+\\?", re.IGNORECASE)
_MACOS_USER_RE = re.compile(r"/Users/[^/\s\"'<>|]+/?")
_LINUX_USER_RE = re.compile(r"/home/[^/\s\"'<>|]+/?")
_MEI_BUNDLE_RE = re.compile(r"(?:[A-Za-z]:\\[^\"'\s]+|/[^\"'\s]+)[/\\]_MEI[A-Za-z0-9]+[/\\]")
_SITE_PACKAGES_RE = re.compile(r".*[/\\]site-packages[/\\](.+)", re.IGNORECASE)
_FRAME_REMOVED_KEYS = ("vars", "locals", "pre_context", "context_line", "post_context")


class FatalNativeCrashError(RuntimeError):
    """Synthetic exception representing a native crash captured by faulthandler."""


def scrub_text(
    value: str,
    *,
    project_root: Path | None = None,
    max_length: int = MAX_TEXT_LENGTH,
) -> str:
    """Remove local user home prefixes and truncate long strings."""
    text = value
    if project_root is not None:
        root_str = str(project_root)
        if root_str:
            text = text.replace(root_str + "/", "").replace(root_str + "\\", "")
            text = text.replace(root_str, "<app>")
    text = _MEI_BUNDLE_RE.sub("<bundle>/", text)
    text = _WINDOWS_USER_RE.sub(lambda _m: "<user_home>\\", text)
    text = _MACOS_USER_RE.sub("<user_home>/", text)
    text = _LINUX_USER_RE.sub("<user_home>/", text)
    if max_length > 3 and len(text) > max_length:
        return text[: max_length - 3] + "..."
    return text


def scrub_path(raw: str, *, project_root: Path | None = None) -> str:
    """Normalize a stack frame path to a relative or scrubbed form."""
    if not raw:
        return raw
    normalized = raw.replace("\\", "/")
    if project_root is not None:
        root_norm = str(project_root).replace("\\", "/").rstrip("/")
        if root_norm and normalized.startswith(root_norm + "/"):
            return normalized[len(root_norm) + 1 :]
    site_match = _SITE_PACKAGES_RE.match(raw)
    if site_match is not None:
        tail = str(site_match.group(1)).replace("\\", "/")
        return "<site-packages>/" + tail
    mei_scrubbed = _MEI_BUNDLE_RE.sub("<bundle>/", raw)
    if mei_scrubbed != raw:
        return mei_scrubbed.replace("\\", "/")
    return scrub_text(raw, project_root=project_root, max_length=MAX_TEXT_LENGTH).replace("\\", "/")


def _scrub_frame(raw_frame: object, *, project_root: Path | None) -> dict[str, Any] | None:
    if not isinstance(raw_frame, dict):
        return None
    frame = {k: v for k, v in raw_frame.items() if k not in _FRAME_REMOVED_KEYS}
    for path_key in ("filename", "abs_path"):
        raw_path = frame.get(path_key)
        if isinstance(raw_path, str):
            frame[path_key] = scrub_path(raw_path, project_root=project_root)
    return frame


def _scrub_exception_item(raw_item: object, *, project_root: Path | None) -> dict[str, Any] | None:
    if not isinstance(raw_item, dict):
        return None
    item = dict(raw_item)
    raw_value = item.get("value")
    if isinstance(raw_value, str):
        item["value"] = scrub_text(raw_value, project_root=project_root)
    raw_stack = item.get("stacktrace")
    if isinstance(raw_stack, dict):
        stack = dict(raw_stack)
        raw_frames = stack.get("frames")
        if isinstance(raw_frames, list):
            stack["frames"] = [
                cleaned
                for f in raw_frames
                if (cleaned := _scrub_frame(f, project_root=project_root)) is not None
            ]
        item["stacktrace"] = stack
    return item


def scrub_exception_list(
    items: object,
    *,
    project_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Sanitize PostHog ``$exception_list`` entries and strip local variables."""
    if not isinstance(items, list):
        return []
    return [
        cleaned
        for raw_item in items
        if (cleaned := _scrub_exception_item(raw_item, project_root=project_root)) is not None
    ]


def exception_signature(event: Mapping[str, Any]) -> str:
    """Compute a stable deduplication key for a ``$exception`` event."""
    props = event.get("properties")
    if not isinstance(props, Mapping):
        return "unknown"
    exc_list = props.get("$exception_list")
    if not isinstance(exc_list, list) or not exc_list:
        return str(props.get("source") or "unknown")
    primary = exc_list[-1]
    if not isinstance(primary, Mapping):
        return "unknown"
    exc_type = str(primary.get("type") or "Exception")
    top_file = ""
    top_line = ""
    stack = primary.get("stacktrace")
    if isinstance(stack, Mapping):
        frames = stack.get("frames")
        if isinstance(frames, list) and frames:
            chosen = next(
                (f for f in reversed(frames) if isinstance(f, Mapping) and f.get("in_app")),
                frames[-1],
            )
            if isinstance(chosen, Mapping):
                top_file = str(chosen.get("filename") or "")
                top_line = str(chosen.get("lineno") or "")
    return f"{exc_type}:{top_file}:{top_line}"


class ExceptionRateLimiter:
    """Per-session cap and short-window deduplicator for exception events."""

    def __init__(
        self,
        *,
        max_per_session: int = DEFAULT_MAX_EXCEPTIONS_PER_SESSION,
        dedup_window_sec: float = DEFAULT_DEDUP_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_per_session = max(0, int(max_per_session))
        self._dedup_window_sec = max(0.0, float(dedup_window_sec))
        self._clock = clock
        self._lock = threading.Lock()
        self._sent_count = 0
        self._last_seen: dict[str, float] = {}

    def allow(self, signature: str) -> bool:
        now = self._clock()
        with self._lock:
            if self._sent_count >= self._max_per_session:
                return False
            prev = self._last_seen.get(signature)
            if prev is not None and (now - prev) < self._dedup_window_sec:
                return False
            self._last_seen[signature] = now
            self._sent_count += 1
            return True


def scrub_event(
    event: dict[str, Any],
    *,
    project_root: Path | None = None,
    limiter: ExceptionRateLimiter | None = None,
) -> dict[str, Any] | None:
    """Sanitize any outbound PostHog event and drop duplicate/excessive exceptions."""
    props_raw = event.get("properties")
    props: dict[str, Any] = dict(props_raw) if isinstance(props_raw, dict) else {}
    props["$process_person_profile"] = False
    props["$geoip_disable"] = True
    event["properties"] = props

    if event.get("event") == "$exception":
        if "$exception_list" in props:
            props["$exception_list"] = scrub_exception_list(
                props["$exception_list"],
                project_root=project_root,
            )
        if isinstance(props.get("native_traceback"), str):
            props["native_traceback"] = scrub_text(
                props["native_traceback"],
                project_root=project_root,
                max_length=MAX_CRASH_TRACE_LENGTH,
            )
        if limiter is not None and not limiter.allow(exception_signature(event)):
            return None
    return event


def read_and_clear_crash_log(
    path: Path,
    *,
    project_root: Path | None = None,
    max_chars: int = MAX_CRASH_TRACE_LENGTH,
) -> str | None:
    """Read and clear a non-empty faulthandler crash dump file."""
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            if path.is_file():
                path.unlink()
    if not raw:
        return None
    return scrub_text(raw, project_root=project_root, max_length=max_chars)
