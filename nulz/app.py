#!/usr/bin/env python3
"""nulz - universal multi-ECU telemetry, ROM calibration, flashing, and AI/MCP workbench."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nulz import (
    PRODUCT_NAME,
    PRODUCT_SHORT_NAME,
    PRODUCT_SLUG,
    __version__,
)
from nulz import cli as dashboard_cli
from nulz import logfile as dashboard_log
from nulz.controller import (
    CONTROL_QUEUE_SIZE,
    RUN_METRICS,
    DashboardController,
    ViewSnapshot,
    default_recording_name,
    format_metric,
    format_replay_time,
    hero_catalog,
    schema_status,
)

LOG = dashboard_log.logger()


def build_parser():
    return dashboard_cli.build_parser(
        platform=sys.platform,
        description=__doc__,
    )


def _launch_qt(plan: dashboard_cli.LaunchDashboard) -> int:
    from nulz.qt_ui.launch import launch_qt

    return launch_qt(plan)


def main(argv=None) -> int:
    return dashboard_cli.main(
        argv,
        launch=_launch_qt,
        platform=sys.platform,
        description=__doc__,
        log=LOG,
    )


if __name__ == "__main__":
    raise SystemExit(main())
