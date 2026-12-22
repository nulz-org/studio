"""Shared helpers for offscreen PySide6 workbench test modules."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QApplication

from nulz import cli

if TYPE_CHECKING:
    from pathlib import Path


def ensure_qt_app() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(["pytest"])
    return app


def make_plan(settings_path: Path | None = None, *, demo: bool = False) -> cli.LaunchDashboard:
    argv = ["--no-auto-connect", "--no-log-file"]
    if demo:
        argv.append("--demo")
    if settings_path is not None:
        argv.extend(["--settings", str(settings_path)])
    plan = cli.parse_cli(argv)
    assert isinstance(plan, cli.LaunchDashboard)
    return plan
