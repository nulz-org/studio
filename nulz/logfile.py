"""Bounded log file of the telemetry dashboard.

The file records what an operator cannot see after the fact: the start of a
run, the state of the telemetry source, failures of the recording and of the
live value feed, and every exception that would otherwise reach a stream the
platform discards. The Windows launcher starts the application through
`pythonw.exe`, which has no console, so an unhandled exception leaves no
other trace.

The file never records telemetry values, so it grows with events and not with
the length of a run, and rotation bounds it: `MAX_BYTES` per file and
`BACKUP_COUNT` older files beside it.
"""

from __future__ import annotations

import logging
import sys
import threading
import traceback
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING

from nulz import PRODUCT_SLUG
from nulz import analytics as dashboard_analytics
from nulz import settings as dashboard_settings

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

FILE_NAME = f"{PRODUCT_SLUG}.log"
LOGGER_NAME = PRODUCT_SLUG
MAX_BYTES = 512 * 1024
BACKUP_COUNT = 2
FLASHER_FILE_NAME = "flasher.log"
FLASHER_LOGGER_NAME = f"{PRODUCT_SLUG}.flasher"
FLASHER_MAX_BYTES = 2 * 1024 * 1024
FLASHER_BACKUP_COUNT = 5
FORMAT = "%(asctime)s %(levelname)s %(message)s"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_LEVEL_BY_NAME: dict[str, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


@dataclass
class UnhandledErrors:
    failed: bool = False


def resolve_level(level: str | int | None) -> int:
    """Resolve a configured level name or stdlib logging int to a logging level."""
    if isinstance(level, int) and not isinstance(level, bool):
        return level if level in _LEVEL_BY_NAME.values() else logging.INFO
    name = dashboard_settings.normalize_log_level(level)
    return _LEVEL_BY_NAME[name]


def current_level() -> int:
    """Return the active stdlib logging level for the dashboard logger."""
    return logger().level


def set_level(level: str | int) -> int:
    """Apply ``level`` immediately to the dashboard logger (and flasher when more verbose).

    The dedicated ECU flasher audit logger never rises above ``INFO`` so flash
    session transcripts remain recorded even when the main log is set to
    ``WARNING`` or ``ERROR``.
    """
    resolved = resolve_level(level)
    logger().setLevel(resolved)
    flasher_logger()
    return resolved


def logger() -> logging.Logger:
    """Return the dashboard logger, silent until a file is configured."""
    log = logging.getLogger(LOGGER_NAME)
    log.propagate = False
    if not log.handlers:
        log.addHandler(logging.NullHandler())
    if log.level == logging.NOTSET:
        log.setLevel(logging.INFO)
    return log


def flasher_logger() -> logging.Logger:
    """Return the dedicated ECU flasher logger, silent until configured."""
    log = logging.getLogger(FLASHER_LOGGER_NAME)
    log.propagate = False
    if not log.handlers:
        log.addHandler(logging.NullHandler())
    target = min(current_level(), logging.INFO)
    if log.level != target:
        log.setLevel(target)
    return log


def default_path(
    product_name: str,
    product_slug: str,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-user log file, beside the settings file."""
    return dashboard_settings.default_path(
        product_name,
        product_slug,
        platform=platform,
        environ=environ,
    ).with_name(FILE_NAME)


def flasher_default_path(
    product_name: str,
    product_slug: str,
    *,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-user dedicated flasher log file, beside the settings file."""
    return dashboard_settings.default_path(
        product_name,
        product_slug,
        platform=platform,
        environ=environ,
    ).with_name(FLASHER_FILE_NAME)


def _active_log_path() -> Path | None:
    log = logging.getLogger(LOGGER_NAME)
    for handler in tuple(log.handlers):
        if isinstance(handler, logging.FileHandler) and not type(handler).__module__.startswith(
            "_pytest."
        ):
            return Path(handler.baseFilename)
    return None


def log_directory(
    product_name: str,
    product_slug: str,
    *,
    log_file: Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the directory storing application diagnostic logs (``nulz.log``, ``flasher.log``)."""
    if log_file is not None:
        return Path(log_file).parent
    if platform is None and environ is None:
        active = _active_log_path()
        if active is not None:
            return active.parent
    return default_path(
        product_name,
        product_slug,
        platform=platform,
        environ=environ,
    ).parent


def _configure_rotating(
    log: logging.Logger,
    path: str | Path,
    *,
    max_bytes: int,
    backup_count: int,
    delay: bool = False,
) -> logging.Logger:
    for handler in tuple(log.handlers):
        log.removeHandler(handler)
        handler.close()
    target = Path(path).expanduser()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            target,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=delay,
        )
    except OSError:
        log.addHandler(logging.NullHandler())
        return log
    handler.setFormatter(logging.Formatter(FORMAT, TIME_FORMAT))
    log.addHandler(handler)
    return log


def configure(
    path: str | Path,
    *,
    max_bytes: int = MAX_BYTES,
    backup_count: int = BACKUP_COUNT,
    level: str | int | None = None,
) -> logging.Logger:
    """Send the dashboard log to a rotating file at path.

    A file that cannot be opened leaves the logger silent instead of ending
    the run, because the log is a diagnostic and not a function of the
    dashboard.
    """
    if level is not None:
        set_level(level)
    return _configure_rotating(
        logger(),
        path,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def configure_flasher(
    path: str | Path,
    *,
    max_bytes: int = FLASHER_MAX_BYTES,
    backup_count: int = FLASHER_BACKUP_COUNT,
) -> logging.Logger:
    """Send ECU flasher activity to a dedicated rotating ``flasher.log`` file."""
    return _configure_rotating(
        flasher_logger(),
        path,
        max_bytes=max_bytes,
        backup_count=backup_count,
        delay=True,
    )


def install_hooks(log: logging.Logger, root: object | None = None) -> UnhandledErrors:
    """Report unhandled errors to the log and available stderr; retain failure."""
    errors = UnhandledErrors()

    def report(
        message: str,
        kind: type[BaseException],
        value: BaseException | None,
        trace: TracebackType | None,
        *,
        source: str = "sys",
    ) -> None:
        errors.failed = True
        try:
            if value is not None:
                log.error(message, exc_info=(kind, value, trace))
                dashboard_analytics.capture_exception(
                    (kind, value, trace),
                    source=source,
                    handled=False,
                )
            else:
                log.error(message)
        finally:
            if sys.stderr is not None and value is not None:
                traceback.print_exception(kind, value, trace, file=sys.stderr)

    def on_exception(
        kind: type[BaseException],
        value: BaseException,
        trace: TracebackType | None,
    ) -> None:
        report("unhandled exception", kind, value, trace, source="sys")

    sys.excepthook = on_exception

    def on_thread_exception(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread is not None else "unknown"
        report(
            f"unhandled exception in thread {name}",
            args.exc_type,
            args.exc_value,
            args.exc_traceback,
            source="thread",
        )

    threading.excepthook = on_thread_exception
    if root is not None:
        setattr(root, "report_callback_exception", on_exception)  # noqa: B010
    return errors
