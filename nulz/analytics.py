"""Anonymous product analytics and error tracking powered by PostHog SDK."""

from __future__ import annotations

import contextlib
import faulthandler
import locale
import logging
import os
import platform as py_platform
import sys
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from posthog import Posthog

from nulz import TELEMETRY_HOST, TELEMETRY_PUBLIC_API_KEY, __version__
from nulz._analytics_scrub import (
    ExceptionRateLimiter,
    FatalNativeCrashError,
    read_and_clear_crash_log,
    scrub_event,
)
from nulz._analytics_spool import (
    SPOOL_FILE_NAME as _SPOOL_FILE_NAME,
)
from nulz._analytics_spool import (
    BatchSendOutcome,
    DiskEventSpool,
    SpoolWorker,
    send_v1_batch,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from types import TracebackType

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
CRASH_LOG_NAME = "crash.log"
SPOOL_FILE_NAME = _SPOOL_FILE_NAME
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_IN_APP_MODULES = ["nulz", "nulz_studio_sdk", "nulz_telemetry"]


def _ignore_posthog_error(*_args: object, **_kwargs: object) -> None:
    return


def _discard_lane_queue(lane: object) -> None:
    queue = getattr(lane, "queue", None)
    if queue is None:
        return
    get_nowait = getattr(queue, "get_nowait", None)
    task_done = getattr(queue, "task_done", None)
    if not callable(get_nowait):
        return
    while True:
        try:
            get_nowait()
        except Exception:  # noqa: BLE001
            break
        if callable(task_done):
            with contextlib.suppress(Exception):
                task_done()


def _pause_and_discard_lanes(client: object) -> None:
    lanes = getattr(client, "_lanes", ())
    if not isinstance(lanes, (list, tuple)):
        return
    for lane in lanes:
        close_fn = getattr(lane, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()
        consumers = getattr(lane, "consumers", ())
        if isinstance(consumers, (list, tuple)):
            for consumer in consumers:
                pause_fn = getattr(consumer, "pause", None)
                if callable(pause_fn):
                    with contextlib.suppress(Exception):
                        pause_fn()
        _discard_lane_queue(lane)


def _quiet_shutdown(client: object) -> None:
    shutdown_fn = getattr(client, "shutdown", None)
    if callable(shutdown_fn):
        with contextlib.suppress(Exception):
            shutdown_fn()


def _stop_posthog_client(
    client: object,
    *,
    drain: bool,
    timeout_seconds: float = 1.5,
) -> None:
    if not drain:
        with contextlib.suppress(Exception):
            setattr(client, "disabled", True)  # noqa: B010
        _pause_and_discard_lanes(client)
        threading.Thread(
            target=_quiet_shutdown,
            args=(client,),
            name="nulz-analytics-optout",
            daemon=True,
        ).start()
        return

    worker = threading.Thread(
        target=_quiet_shutdown,
        args=(client,),
        name="nulz-analytics-shutdown",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=max(0.0, float(timeout_seconds)))
    if worker.is_alive():
        _pause_and_discard_lanes(client)


def _silence_posthog_logger() -> None:
    ph_log = logging.getLogger("posthog")
    ph_log.propagate = False
    ph_log.setLevel(logging.CRITICAL + 1)
    if not ph_log.handlers:
        ph_log.addHandler(logging.NullHandler())


def is_env_disabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when environment variables opt out of telemetry."""
    env = os.environ if environ is None else environ
    if env.get("DO_NOT_TRACK", "").strip().lower() in _TRUTHY:
        return True
    if env.get("NULZ_TELEMETRY", "").strip().lower() in _FALSY:
        return True
    if env.get("CI", "").strip().lower() in _TRUTHY:
        return True
    return "PYTEST_CURRENT_TEST" in env


def resolve_endpoint(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Resolve ``(host, api_key)`` from environment overrides or brand defaults."""
    env = os.environ if environ is None else environ
    host = (env.get("NULZ_TELEMETRY_HOST") or TELEMETRY_HOST).strip().rstrip("/")
    api_key = (env.get("NULZ_TELEMETRY_PUBLIC_API_KEY") or TELEMETRY_PUBLIC_API_KEY).strip()
    return host, api_key


def normalize_os_name(plat: str | None = None) -> str:
    raw = (sys.platform if plat is None else plat).lower()
    if raw.startswith("win"):
        return "windows"
    if raw == "darwin":
        return "macos"
    if raw.startswith("linux"):
        return "linux"
    return raw


def normalize_arch(machine: str | None = None) -> str:
    raw = (py_platform.machine() if machine is None else machine).strip().lower()
    if raw in {"amd64", "x86_64", "x64"}:
        return "x64"
    if raw in {"arm64", "aarch64"}:
        return "arm64"
    return raw or "unknown"


def detect_locale() -> str:
    try:
        loc, _enc = locale.getlocale()
        if loc is not None and loc != "":
            return str(loc)
    except (ValueError, TypeError, OSError):
        pass
    return "unknown"


@lru_cache(maxsize=1)
def official_plugin_ids() -> frozenset[str]:
    """Return known built-in and catalog plugin IDs safe to include in telemetry."""
    from nulz.plugins import (  # noqa: PLC0415
        DBC_CAN_PLUGIN_ID,
        SUBARU_PLUGIN_ID,
        UDS_FLASH_PLUGIN_ID,
    )
    from nulz.plugins.catalog_models import load_bundled_catalog  # noqa: PLC0415
    from nulz.plugins.host_context import CORE_PLUGIN_ID  # noqa: PLC0415

    ids = {CORE_PLUGIN_ID, DBC_CAN_PLUGIN_ID, SUBARU_PLUGIN_ID, UDS_FLASH_PLUGIN_ID}
    with contextlib.suppress(Exception):
        for entry in load_bundled_catalog():
            if entry.plugin_id:
                ids.add(entry.plugin_id)
    return frozenset(ids)


@lru_cache(maxsize=1)
def official_provider_ids() -> frozenset[str]:
    """Return built-in flash/demo provider IDs safe to include in telemetry."""
    from nulz.plugins import UDS_FLASH_PROVIDER_ID  # noqa: PLC0415

    return frozenset({UDS_FLASH_PROVIDER_ID, "sim.flash", "universal"})


def sanitize_plugin_id(plugin_id: str | None) -> str:
    """Return ``plugin_id`` if official/built-in, otherwise ``'custom'``."""
    raw = (plugin_id or "").strip()
    if not raw:
        return "none"
    if raw in official_plugin_ids():
        return raw
    return "custom"


def sanitize_provider_id(provider_id: str | None) -> str:
    """Return ``provider_id`` if built-in or under an official plugin namespace."""
    raw = (provider_id or "").strip()
    if not raw:
        return "none"
    known_plugins = official_plugin_ids()
    if raw in official_provider_ids() or raw in known_plugins:
        return raw
    if any(raw.startswith(pid + ".") for pid in known_plugins):
        return raw
    return "custom"


def filter_official_plugins(plugin_ids: list[str] | tuple[str, ...]) -> list[str]:
    known = official_plugin_ids()
    return sorted({pid for pid in plugin_ids if pid in known})


def build_super_properties(
    *,
    theme: str = "dark",
    unit_system: str = "metric",
) -> dict[str, Any]:
    return {
        "app_version": __version__,
        "os": normalize_os_name(),
        "os_version": py_platform.release(),
        "arch": normalize_arch(),
        "python_version": py_platform.python_version(),
        "packaged": bool(getattr(sys, "frozen", False)),
        "locale": detect_locale(),
        "theme": theme,
        "unit_system": unit_system,
        "$process_person_profile": False,
        "$geoip_disable": True,
    }


def _clean_properties(properties: Mapping[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "$process_person_profile": False,
        "$geoip_disable": True,
    }
    if properties is None:
        return out
    for key, value in properties.items():
        if value is not None:
            out[str(key)] = value
    return out


class AnalyticsClient:
    """Thread-safe, fail-silent wrapper around the official PostHog Python SDK."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        distinct_id: str,
        enabled: bool = True,
        host: str = TELEMETRY_HOST,
        api_key: str = TELEMETRY_PUBLIC_API_KEY,
        theme: str = "dark",
        unit_system: str = "metric",
        smoke_test: bool = False,
        environ: Mapping[str, str] | None = None,
        project_root: Path = PACKAGE_ROOT,
        client_factory: Callable[..., Any] | None = None,
        spool_path: Path | None = None,
        spool_sender: Callable[[list[dict[str, Any]]], BatchSendOutcome] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._distinct_id = distinct_id.strip() or str(uuid.uuid4())
        self._host = host.strip().rstrip("/")
        self._api_key = api_key.strip()
        self._smoke_test = smoke_test
        self._env_disabled = is_env_disabled(environ)
        self._user_enabled = bool(enabled)
        self._project_root = project_root
        self._client_factory = client_factory or Posthog
        self._spool: DiskEventSpool | None = (
            DiskEventSpool(spool_path)
            if spool_path is not None and client_factory is None
            else None
        )
        self._spool_sender = spool_sender
        self._spool_worker: SpoolWorker | None = None
        self._limiter = ExceptionRateLimiter()
        self._super_props = build_super_properties(theme=theme, unit_system=unit_system)
        self._client: Any | None = None
        self._started_at = time.monotonic()
        self._had_unhandled_error = False
        self._crash_file: TextIO | None = None
        self._crash_log_path: Path | None = None
        self._edit_lock = threading.Lock()
        self._pending_edits: dict[tuple[str, str], int] = {}
        self._last_edit_flush = time.monotonic()

        if self.is_active:
            self._init_posthog_locked()
        elif (
            not self._user_enabled
            and not self._smoke_test
            and not self._env_disabled
            and self._spool is not None
        ):
            self._spool.clear()

    @property
    def is_active(self) -> bool:
        return (
            self._user_enabled
            and not self._smoke_test
            and not self._env_disabled
            and bool(self._api_key)
            and bool(self._host)
        )

    @property
    def distinct_id(self) -> str:
        return self._distinct_id

    @property
    def had_unhandled_error(self) -> bool:
        return self._had_unhandled_error

    @property
    def session_duration_sec(self) -> int:
        return max(0, round(time.monotonic() - self._started_at))

    def _before_send(self, event: dict[str, Any]) -> dict[str, Any] | None:
        scrubbed = scrub_event(event, project_root=self._project_root, limiter=self._limiter)
        if scrubbed is None:
            return None
        with self._lock:
            spool = self._spool if self.is_active else None
            worker = self._spool_worker if self.is_active else None
        if spool is not None and spool.append(scrubbed) and worker is not None:
            worker.notify_enqueued()
        return scrubbed

    def _init_posthog_locked(self) -> None:
        if self._client is not None:
            return
        _silence_posthog_logger()
        use_spool = self._spool is not None
        try:
            self._client = self._client_factory(
                self._api_key,
                host=self._host,
                send=not use_spool,
                disable_geoip=True,
                is_server=False,
                enable_exception_autocapture=False,
                capture_exception_code_variables=False,
                in_app_modules=list(_IN_APP_MODULES),
                project_root=str(self._project_root),
                super_properties=dict(self._super_props),
                before_send=self._before_send,
                capture_compression="gzip",
                max_queue_size=256,
                flush_at=20,
                flush_interval=10.0,
                timeout=3.0,
                max_retries=1,
                on_error=_ignore_posthog_error,
            )
        except Exception:  # noqa: BLE001
            self._client = None
            return
        if self._spool is not None and self._spool_worker is None:
            sender = self._spool_sender or (
                lambda batch: send_v1_batch(self._host, self._api_key, batch)
            )
            worker = SpoolWorker(self._spool, sender)
            worker.start()
            self._spool_worker = worker

    def set_enabled(self, enabled: bool) -> None:  # noqa: FBT001
        client_to_close: Any | None = None
        worker_to_close: SpoolWorker | None = None
        spool_to_clear: DiskEventSpool | None = None
        with self._lock:
            self._user_enabled = bool(enabled)
            if self.is_active:
                self._init_posthog_locked()
            else:
                if self._client is not None:
                    client_to_close = self._client
                    self._client = None
                if self._spool_worker is not None:
                    worker_to_close = self._spool_worker
                    self._spool_worker = None
                if not enabled and self._spool is not None:
                    spool_to_clear = self._spool
        if not enabled:
            with self._edit_lock:
                self._pending_edits.clear()
        if worker_to_close is not None:
            worker_to_close.stop(drain=False)
        if spool_to_clear is not None:
            spool_to_clear.clear()
        if client_to_close is not None:
            _stop_posthog_client(client_to_close, drain=False)

    def update_context(
        self,
        *,
        theme: str | None = None,
        unit_system: str | None = None,
    ) -> None:
        with self._lock:
            if theme is not None:
                self._super_props["theme"] = theme
            if unit_system is not None:
                self._super_props["unit_system"] = unit_system
            if self._client is not None and hasattr(self._client, "super_properties"):
                self._client.super_properties = dict(self._super_props)

    def track(self, event: str, properties: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            client = self._client if self.is_active else None
            distinct_id = self._distinct_id
        if client is None:
            return
        with contextlib.suppress(Exception):
            client.capture(
                event,
                distinct_id=distinct_id,
                properties=_clean_properties(properties),
                disable_geoip=True,
            )

    def record_rom_table_edit(
        self,
        *,
        widget_type: str,
        op: str,
        cells_count: int = 1,
        debounce_sec: float = 15.0,
    ) -> None:
        """Coalesce rapid ROM table edits into periodic summary events."""
        if not self.is_active:
            return
        to_emit: list[tuple[str, str, int]] = []
        now = time.monotonic()
        with self._edit_lock:
            key = (widget_type, op)
            self._pending_edits[key] = self._pending_edits.get(key, 0) + max(1, int(cells_count))
            if (now - self._last_edit_flush) >= debounce_sec:
                to_emit = [(wt, o, cnt) for (wt, o), cnt in self._pending_edits.items()]
                self._pending_edits.clear()
                self._last_edit_flush = now
        for wt, o, cnt in to_emit:
            self.track("rom_table_edited", {"widget_type": wt, "op": o, "cells_count": cnt})

    def flush_rom_table_edits(self) -> None:
        with self._edit_lock:
            to_emit = [(wt, o, cnt) for (wt, o), cnt in self._pending_edits.items()]
            self._pending_edits.clear()
            self._last_edit_flush = time.monotonic()
        for wt, o, cnt in to_emit:
            self.track("rom_table_edited", {"widget_type": wt, "op": o, "cells_count": cnt})

    def capture_exception(  # noqa: PLR0913
        self,
        exc: BaseException | tuple[type[BaseException], BaseException, TracebackType | None],
        *,
        source: str,
        handled: bool = False,
        level: str = "error",
        properties: Mapping[str, Any] | None = None,
        mark_session_error: bool = True,
    ) -> None:
        if not handled and mark_session_error:
            self._had_unhandled_error = True
        with self._lock:
            client = self._client if self.is_active else None
            distinct_id = self._distinct_id
        if client is None:
            return
        props = _clean_properties(properties)
        props["source"] = source
        props["handled"] = handled
        with contextlib.suppress(Exception):
            client.capture_exception(
                exc,
                level=level,
                distinct_id=distinct_id,
                properties=props,
                disable_geoip=True,
            )

    def enable_faulthandler(self, crash_log_path: Path) -> bool:
        """Report any prior native crash log, then arm faulthandler for this run."""
        prev_trace = read_and_clear_crash_log(crash_log_path, project_root=self._project_root)
        if prev_trace is not None and prev_trace != "":
            first_line = prev_trace.splitlines()[0][:200]
            self.capture_exception(
                FatalNativeCrashError(first_line or "Fatal native crash in previous session"),
                source="faulthandler",
                handled=False,
                level="fatal",
                properties={"native_traceback": prev_trace},
                mark_session_error=False,
            )
        try:
            crash_log_path.parent.mkdir(parents=True, exist_ok=True)
            handle = crash_log_path.open("w", encoding="utf-8")
            faulthandler.enable(file=handle, all_threads=True)
        except OSError:
            return False
        with self._lock:
            self._crash_file = handle
            self._crash_log_path = crash_log_path
        return True

    def flush(self, timeout_seconds: float = 1.5) -> None:
        self.flush_rom_table_edits()
        with self._lock:
            worker = self._spool_worker
            client = self._client
        if worker is not None:
            worker.flush(timeout_seconds=timeout_seconds)
            return
        if client is None:
            return
        with contextlib.suppress(Exception):
            client.flush(timeout_seconds=timeout_seconds)

    def shutdown(self) -> None:
        self.flush_rom_table_edits()
        with self._lock:
            client = self._client
            self._client = None
            worker = self._spool_worker
            self._spool_worker = None
            crash_file = self._crash_file
            crash_path = self._crash_log_path
            self._crash_file = None
            self._crash_log_path = None

        if crash_file is not None:
            with contextlib.suppress(Exception):
                faulthandler.disable()
            with contextlib.suppress(OSError):
                crash_file.close()
            if crash_path is not None:
                with contextlib.suppress(OSError):
                    if crash_path.is_file() and crash_path.stat().st_size == 0:
                        crash_path.unlink()

        if worker is not None:
            worker.stop(drain=True, timeout_seconds=1.5)
            if client is not None:
                _stop_posthog_client(client, drain=False)
        elif client is not None:
            _stop_posthog_client(client, drain=True, timeout_seconds=1.5)


_GLOBAL_LOCK = threading.Lock()
_GLOBAL_CLIENT: AnalyticsClient | None = None


def configure(  # noqa: PLR0913
    *,
    distinct_id: str,
    enabled: bool = True,
    theme: str = "dark",
    unit_system: str = "metric",
    smoke_test: bool = False,
    environ: Mapping[str, str] | None = None,
    spool_path: Path | None = None,
) -> AnalyticsClient:
    """Initialize and install the process-wide analytics client."""
    host, api_key = resolve_endpoint(environ)
    client = AnalyticsClient(
        distinct_id=distinct_id,
        enabled=enabled,
        host=host,
        api_key=api_key,
        theme=theme,
        unit_system=unit_system,
        smoke_test=smoke_test,
        environ=environ,
        spool_path=spool_path,
    )
    previous: AnalyticsClient | None = None
    with _GLOBAL_LOCK:
        global _GLOBAL_CLIENT  # noqa: PLW0603
        previous = _GLOBAL_CLIENT
        _GLOBAL_CLIENT = client
    if previous is not None:
        previous.shutdown()
    return client


def get_client() -> AnalyticsClient | None:
    with _GLOBAL_LOCK:
        return _GLOBAL_CLIENT


def track(event: str, properties: Mapping[str, Any] | None = None) -> None:
    client = get_client()
    if client is not None:
        client.track(event, properties)


def record_rom_table_edit(
    *,
    widget_type: str,
    op: str,
    cells_count: int = 1,
) -> None:
    client = get_client()
    if client is not None:
        client.record_rom_table_edit(widget_type=widget_type, op=op, cells_count=cells_count)


def capture_exception(
    exc: BaseException | tuple[type[BaseException], BaseException, TracebackType | None],
    *,
    source: str,
    handled: bool = False,
    level: str = "error",
    properties: Mapping[str, Any] | None = None,
) -> None:
    client = get_client()
    if client is not None:
        client.capture_exception(
            exc,
            source=source,
            handled=handled,
            level=level,
            properties=properties,
        )


def set_enabled(enabled: bool) -> None:  # noqa: FBT001
    client = get_client()
    if client is not None:
        client.set_enabled(enabled)


def update_context(*, theme: str | None = None, unit_system: str | None = None) -> None:
    client = get_client()
    if client is not None:
        client.update_context(theme=theme, unit_system=unit_system)


def enable_faulthandler(crash_log_path: Path) -> bool:
    client = get_client()
    if client is None:
        return False
    return client.enable_faulthandler(crash_log_path)


def track_rom_opened(
    *,
    def_format: str,
    has_checksum_provider: bool,
    open_rom_count: int,
) -> None:
    track(
        "rom_opened",
        {
            "def_format": def_format or "unknown",
            "checksum_status": "supported" if has_checksum_provider else "unsupported",
            "open_rom_count": int(open_rom_count),
        },
    )


def track_rom_saved(
    *,
    def_format: str,
    checksum_recalculated: bool,
    tables_modified_count: int,
) -> None:
    track(
        "rom_saved",
        {
            "def_format": def_format or "unknown",
            "checksum_recalculated": bool(checksum_recalculated),
            "tables_modified_count": int(tables_modified_count),
        },
    )


def track_flash_preflight(
    *,
    operation: str,
    provider_id: str,
    passed: bool,
    blocker_codes: list[str] | tuple[str, ...],
) -> None:
    track(
        "flash_preflight_completed",
        {
            "operation": operation,
            "provider": sanitize_provider_id(provider_id),
            "passed": bool(passed),
            "blocker_codes": list(blocker_codes)[:10],
        },
    )


def track_flash_finished(  # noqa: PLR0913
    *,
    operation: str,
    provider_id: str,
    outcome: str,
    duration_sec: int,
    write_mode: str = "",
    error_kind: str = "",
) -> None:
    props: dict[str, Any] = {
        "operation": operation,
        "provider": sanitize_provider_id(provider_id),
        "outcome": outcome,
        "duration_sec": max(0, int(duration_sec)),
    }
    if write_mode:
        props["write_mode"] = write_mode
    if error_kind:
        props["error_kind"] = error_kind
    track("flash_finished", props)


def track_agent_turn_sent(  # noqa: PLR0913
    *,
    engine: str,
    tool_policy: str,
    mcp_scope: str,
    rom_edit_policy: str,
    attachment_kinds: list[str],
    attachments_count: int,
) -> None:
    track(
        "agent_turn_sent",
        {
            "engine": engine,
            "tool_policy": tool_policy,
            "mcp_scope": mcp_scope,
            "rom_edit_policy": rom_edit_policy,
            "attachments_count": attachments_count,
            "attachment_kinds": attachment_kinds,
            "used_element_picker": attachments_count > 0,
        },
    )


def track_agent_turn_finished(
    *,
    engine: str,
    outcome: str,
    duration_sec: int,
) -> None:
    if not engine:
        return
    track(
        "agent_turn_finished",
        {"engine": engine, "outcome": outcome, "duration_sec": max(0, duration_sec)},
    )


def shutdown() -> None:
    with _GLOBAL_LOCK:
        global _GLOBAL_CLIENT  # noqa: PLW0603
        client = _GLOBAL_CLIENT
        _GLOBAL_CLIENT = None
    if client is not None:
        client.shutdown()
