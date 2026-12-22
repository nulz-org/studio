"""nulz - universal multi-ECU telemetry, ROM calibration, flashing, and AI/MCP workbench."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nulz import (  # noqa: E402
    PRODUCT_NAME,
    PRODUCT_SHORT_NAME,
    PRODUCT_SLUG,
    __version__,
)
from nulz import cli as dashboard_cli  # noqa: E402
from nulz import logfile as dashboard_log  # noqa: E402
from nulz.controller import (  # noqa: E402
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

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

LOG = dashboard_log.logger()

__all__ = [
    "CONTROL_QUEUE_SIZE",
    "LOG",
    "PRODUCT_NAME",
    "PRODUCT_SHORT_NAME",
    "PRODUCT_SLUG",
    "ROOT",
    "RUN_METRICS",
    "DashboardController",
    "ViewSnapshot",
    "__version__",
    "build_parser",
    "default_recording_name",
    "format_metric",
    "format_replay_time",
    "hero_catalog",
    "main",
    "schema_status",
]


def build_parser() -> argparse.ArgumentParser:
    return dashboard_cli.build_parser(
        platform=sys.platform,
        description=__doc__,
    )


def _launch_qt(plan: dashboard_cli.LaunchDashboard) -> int:
    from nulz.qt_ui.launch import launch_qt  # noqa: PLC0415

    return launch_qt(plan)


def main(argv: Sequence[str] | None = None) -> int:
    return dashboard_cli.main(
        argv,
        launch=_launch_qt,
        platform=sys.platform,
        description=__doc__,
        log=LOG,
    )


if __name__ == "__main__":
    raise SystemExit(main())
