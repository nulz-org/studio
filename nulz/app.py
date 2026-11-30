#!/usr/bin/env python3
"""Cross-platform live dashboard for VQ custom CAN telemetry."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.can_dashboard import (
    PRODUCT_NAME,
    PRODUCT_SHORT_NAME,
    PRODUCT_SLUG,
    __version__,
)
from tools.can_dashboard import cli as dashboard_cli
from tools.can_dashboard import logfile as dashboard_log
from tools.can_dashboard.controller import (
    CONTROL_QUEUE_SIZE,
    PAGE_ECHO_TIMEOUT,
    PAGE_FINAL_COMMANDS,
    PAGE_FRAME_SPACING,
    PAGE_METRICS,
    RUN_METRICS,
    TELEMETRY_MAP_SOURCE,
    DashboardController,
    PageRequest,
    ViewSnapshot,
    default_recording_name,
    format_metric,
    format_replay_time,
    hero_catalog,
    identified_rom,
    load_configuration_frames,
    offered_configurations,
    schema_status,
)

LOG = dashboard_log.logger()


def build_parser():
    return dashboard_cli.build_parser(
        platform=sys.platform,
        description=__doc__,
    )


def _launch_qt(plan: dashboard_cli.LaunchDashboard) -> int:
    from tools.can_dashboard.qt_ui.launch import launch_qt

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
