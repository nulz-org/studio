#!/usr/bin/env python3
"""Windows GUI startup supervisor for pythonw.exe launches.

Runs the dashboard as a child process with stdout and stderr captured to
``startup.log`` and displays a native Win32 MessageBox on any nonzero exit
(including missing Qt DLLs, QPA plugin load errors, or import failures) so
``pythonw.exe`` never fails silently.
"""

from __future__ import annotations

import ctypes
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from tools.can_dashboard import PRODUCT_NAME, PRODUCT_SLUG, __version__

STARTUP_LOG_ENV = "VQ_DASHBOARD_STARTUP_LOG"
DEFAULT_LOG_NAME = "startup.log"
MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
MAX_DIALOG_TAIL_LINES = 12
MAX_DIALOG_CHARS = 1200


def resolve_startup_log(cwd: Path | None = None) -> Path:
    """Return a writable path for the startup diagnostic log."""
    override = os.environ.get(STARTUP_LOG_ENV, "").strip()
    if override:
        target = Path(override)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    base = Path.cwd() if cwd is None else Path(cwd)
    candidate = base / DEFAULT_LOG_NAME
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        with candidate.open("a", encoding="utf-8"):
            pass
        return candidate
    except OSError:
        fallback = Path(tempfile.gettempdir()) / f"{PRODUCT_SLUG}-{DEFAULT_LOG_NAME}"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        return fallback


def child_command(argv: list[str], *, executable: str | None = None) -> list[str]:
    """Return the child command line for launching the dashboard app."""
    return [executable or sys.executable, "-m", "tools.can_dashboard.app", *argv]


def format_exit_code(returncode: int) -> str:
    """Format an exit code with hexadecimal NTSTATUS when outside 0..255."""
    if 0 <= returncode <= 255:
        return str(returncode)
    unsigned = returncode & 0xFFFFFFFF
    return f"{returncode} (0x{unsigned:08X})"


def read_log_tail(log_path: Path, *, max_lines: int = MAX_DIALOG_TAIL_LINES) -> str:
    """Return the last non-empty lines of the startup log, bounded in length."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > MAX_DIALOG_CHARS:
        tail = "..." + tail[-(MAX_DIALOG_CHARS - 3) :]
    return tail


def build_failure_message(
    *,
    returncode: int | None,
    log_path: Path,
    detail: str = "",
) -> str:
    """Build a concise user-facing startup failure message."""
    if returncode is not None:
        header = (
            f"{PRODUCT_NAME} v{__version__} exited with code "
            f"{format_exit_code(returncode)}."
        )
    else:
        header = f"{PRODUCT_NAME} v{__version__} could not start."
    parts = [header]
    if detail:
        parts.append(detail.strip())
    tail = read_log_tail(log_path)
    if tail:
        parts.append(f"Last log output:\n{tail}")
    parts.append(f"Full startup log:\n{log_path}")
    return "\n\n".join(parts)


def show_error_dialog(title: str, message: str) -> None:
    """Display a Win32 MessageBoxW on Windows or write to stderr elsewhere."""
    if sys.platform == "win32":
        user32 = getattr(ctypes, "windll", None)
        if user32 is not None and hasattr(user32, "user32"):
            user32.user32.MessageBoxW(0, message, title, MB_OK | MB_ICONERROR)
            return
    sys.stderr.write(f"{title}\n{message}\n")


def run_supervised(
    argv: list[str],
    *,
    cwd: Path | None = None,
    executable: str | None = None,
    runner=subprocess.run,
    dialog=show_error_dialog,
) -> int:
    """Run the dashboard child process and surface any failure visibly."""
    log_path = resolve_startup_log(cwd=cwd)
    command = child_command(argv, executable=executable)
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as stream:
            stream.write(f"[{timestamp}] {PRODUCT_NAME} v{__version__}\n")
            stream.write(f"command: {' '.join(command)}\n")
            stream.flush()
            run_kwargs = {
                "stdout": stream,
                "stderr": subprocess.STDOUT,
                "text": True,
                "check": False,
            }
            if cwd is not None:
                run_kwargs["cwd"] = str(cwd)
            if creationflags:
                run_kwargs["creationflags"] = creationflags
            completed = runner(command, **run_kwargs)
            returncode = int(completed.returncode)
            if returncode != 0:
                stream.write(
                    f"\nexit_code: {format_exit_code(returncode)}\n"
                )
    except OSError as exc:
        try:
            with log_path.open("a", encoding="utf-8", errors="replace") as stream:
                stream.write(f"\nspawn_error: {exc}\n")
        except OSError:
            pass
        dialog(
            f"{PRODUCT_NAME} Startup Error",
            build_failure_message(returncode=None, log_path=log_path, detail=str(exc)),
        )
        return 1

    if returncode != 0:
        dialog(
            f"{PRODUCT_NAME} Startup Error",
            build_failure_message(returncode=returncode, log_path=log_path),
        )
    return returncode


def main(argv: list[str] | None = None) -> int:
    return run_supervised(list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    raise SystemExit(main())
