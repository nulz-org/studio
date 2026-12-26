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

_MEI_BUNDLE_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\r\n\"'<>|]*?|/[^\r\n\"'<>|]*?)[/\\]_MEI[A-Za-z0-9]+[/\\]"
)
_SITE_PACKAGES_PATH_RE = re.compile(r".*[/\\]site-packages[/\\](.+)", re.IGNORECASE)
_SITE_PACKAGES_TEXT_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\r\n\"'<>|]*?|(?<![A-Za-z0-9_:/.-])/[^\r\n\"'<>|]*?)"
    r"[/\\]site-packages[/\\]([^\s\"'<>|,;)\]]+)",
    re.IGNORECASE,
)
_PYTHON_STDLIB_RE = re.compile(
    r".*[/\\](?:python\d+(?:\.\d+)?[/\\]lib|lib[/\\]python\d+\.\d+|Python\d+[/\\]Lib)[/\\](.+)",
    re.IGNORECASE,
)
_QUOTED_ABS_PATH_RE = re.compile(
    r"(?P<q>['\"])(?:[A-Za-z]:(?:\\|/(?!/))[^'\"\r\n]+|\\\\[^'\"\r\n]+|/(?:[^/'\"\r\n]+/)+[^'\"\r\n]*)(?P=q)"
)
_WIN_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][^\\/\r\n\"'<>|]+"
    r"(?:[\\/][^\s\"'<>|,;)\]]+(?:\s+[^\s\"'<>|,;)\]]*\\[^\s\"'<>|,;)\]]+)*)?",
    re.IGNORECASE,
)
_POSIX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])/(?:Users|home)/[^/\r\n\"'<>|]+"
    r"(?:/[^\s\"'<>|,;)\]]+(?:\s+[^\s\"'<>|,;)\]]*/[^\s\"'<>|,;)\]]+)*)?",
)
_WIN_ABS_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:(?:\\|/(?!/))|\\\\)[^\s\"'<>|,;)\]]+"
    r"(?:\s+[^\s\"'<>|,;)\]]*\\[^\s\"'<>|,;)\]]+)*"
)
_POSIX_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:/.-])/(?:[^/\s\"'<>|,;)\]]+/)+[^/\s\"'<>|,;)\]]*")
_ABS_PATH_START_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\|/)")
_VIN_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-HJ-NPR-Za-hj-npr-z0-9]{17})(?![A-Za-z0-9_-])")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_FRAME_REMOVED_KEYS = ("vars", "locals", "pre_context", "context_line", "post_context")


class FatalNativeCrashError(RuntimeError):
    """Synthetic exception representing a native crash captured by faulthandler."""


def _replace_vin(match: re.Match[str]) -> str:
    token = str(match.group(1))
    if not any(ch.isalpha() for ch in token):
        return token
    if sum(ch.isdigit() for ch in token) < 4:
        return token
    if all(ch in _HEX_CHARS for ch in token):
        return token
    return "<vin>"


def _replace_site_packages(match: re.Match[str]) -> str:
    tail = str(match.group(1)).replace("\\", "/")
    return "<site-packages>/" + tail


def scrub_text(
    value: str,
    *,
    project_root: Path | None = None,
    max_length: int = MAX_TEXT_LENGTH,
) -> str:
    """Remove local paths, user home directories, and VINs, then truncate."""
    text = value
    if project_root is not None:
        root_str = str(project_root)
        if root_str:
            text = text.replace(root_str + "/", "").replace(root_str + "\\", "")
            text = text.replace(root_str, "<app>")
    text = _MEI_BUNDLE_RE.sub("<bundle>/", text)
    text = _SITE_PACKAGES_TEXT_RE.sub(_replace_site_packages, text)
    text = _QUOTED_ABS_PATH_RE.sub(lambda m: f"{m.group('q')}<path>{m.group('q')}", text)
    text = _WIN_HOME_PATH_RE.sub("<path>", text)
    text = _POSIX_HOME_PATH_RE.sub("<path>", text)
    text = _WIN_ABS_PATH_RE.sub("<path>", text)
    text = _POSIX_ABS_PATH_RE.sub("<path>", text)
    text = _VIN_RE.sub(_replace_vin, text)
    if max_length > 3 and len(text) > max_length:
        return text[: max_length - 3] + "..."
    return text


def scrub_path(raw: str, *, project_root: Path | None = None) -> str:
    """Normalize a stack frame path to a relative or scrubbed form."""
    if not raw:
        return raw
    normalized = raw.replace("\\", "/")
    root_norm = str(project_root).replace("\\", "/").rstrip("/") if project_root is not None else ""
    if root_norm and normalized.startswith(root_norm + "/"):
        result = normalized[len(root_norm) + 1 :]
    elif (site_match := _SITE_PACKAGES_PATH_RE.match(raw)) is not None:
        result = "<site-packages>/" + str(site_match.group(1)).replace("\\", "/")
    elif (mei_scrubbed := _MEI_BUNDLE_RE.sub("<bundle>/", raw)) != raw:
        result = mei_scrubbed.replace("\\", "/")
    elif (stdlib_match := _PYTHON_STDLIB_RE.match(raw)) is not None:
        result = "<stdlib>/" + str(stdlib_match.group(1)).replace("\\", "/")
    elif _ABS_PATH_START_RE.match(raw):
        result = "<path>"
    else:
        result = scrub_text(raw, project_root=project_root, max_length=MAX_TEXT_LENGTH).replace(
            "\\", "/"
        )
    return result


def _scrub_frame(raw_frame: object, *, project_root: Path | None) -> dict[str, Any] | None:
    if not isinstance(raw_frame, dict):
        return None
    frame = {k: v for k, v in raw_frame.items() if k not in _FRAME_REMOVED_KEYS}
    for path_key in ("filename", "abs_path"):
        raw_path = frame.get(path_key)
        if isinstance(raw_path, str):
            frame[path_key] = scrub_path(raw_path, project_root=project_root)
    return frame


def _scrub_exception_item(
    raw_item: object,
    *,
    project_root: Path | None,
    handled: bool | None = None,
    source: str | None = None,
) -> dict[str, Any] | None:
    if not isinstance(raw_item, dict):
        return None
    item = dict(raw_item)
    raw_value = item.get("value")
    if isinstance(raw_value, str):
        item["value"] = scrub_text(raw_value, project_root=project_root)
    raw_mech = item.get("mechanism")
    mech: dict[str, Any] = dict(raw_mech) if isinstance(raw_mech, dict) else {}
    if handled is not None:
        mech["handled"] = bool(handled)
    if source is not None and source != "":
        mech["type"] = source
    elif "type" not in mech:
        mech["type"] = "generic"
    if source == "faulthandler":
        mech["synthetic"] = True
    item["mechanism"] = mech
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
    handled: bool | None = None,
    source: str | None = None,
) -> list[dict[str, Any]]:
    """Sanitize PostHog ``$exception_list`` entries and strip local variables."""
    if not isinstance(items, list):
        return []
    return [
        cleaned
        for raw_item in items
        if (
            cleaned := _scrub_exception_item(
                raw_item,
                project_root=project_root,
                handled=handled,
                source=source,
            )
        )
        is not None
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
        raw_handled = props.get("handled")
        handled = bool(raw_handled) if isinstance(raw_handled, bool) else None
        raw_source = props.get("source")
        source = str(raw_source) if isinstance(raw_source, str) and raw_source else None
        if "$exception_list" in props:
            props["$exception_list"] = scrub_exception_list(
                props["$exception_list"],
                project_root=project_root,
                handled=handled,
                source=source,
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
