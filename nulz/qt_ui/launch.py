"""PySide6 application launch, signal handling, and --smoke-test / --expect-qpa harness."""

from __future__ import annotations

import os
import signal
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication

from tools.can_dashboard import PRODUCT_NAME, __version__
from tools.can_dashboard import cli as dashboard_cli
from tools.can_dashboard import logfile as dashboard_log
from tools.can_dashboard import settings as dashboard_settings
from tools.can_dashboard.qt_ui.agent import install_agent_plugin
from tools.can_dashboard.qt_ui.rom import install_rom_plugin
from tools.can_dashboard.qt_ui.shell import DashboardMainWindow

LOG = dashboard_log.logger()
CLOSE_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _install_close_signals(app: QApplication, window: DashboardMainWindow) -> QTimer:
    """Poll Python signal delivery from the Qt event loop so SIGINT/SIGTERM close cleanly."""
    requested = {"close": False}

    def _handler(_signum, _frame) -> None:
        requested["close"] = True

    for signum in CLOSE_SIGNALS:
        signal.signal(signum, _handler)

    poll = QTimer(app)
    poll.setInterval(100)

    def _check() -> None:
        if requested["close"]:
            requested["close"] = False
            window.close()
            app.quit()

    poll.timeout.connect(_check)
    poll.start()
    return poll


def launch_qt(plan: dashboard_cli.LaunchDashboard) -> int:
    """Start the PySide6 workbench window for ``plan`` and return its exit code."""
    app = QApplication.instance()
    owns_app = app is None
    if app is None:
        if "QT_SCALE_FACTOR" not in os.environ:
            try:
                loaded_scale = dashboard_settings.load(plan.settings).ui_scale
                if abs(loaded_scale - 1.0) >= 0.01:
                    os.environ["QT_SCALE_FACTOR"] = f"{loaded_scale:.2f}"
            except Exception:
                pass
        try:
            QApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
            )
        except Exception:
            pass
        app = QApplication([sys.argv[0]])
    app.setApplicationName(PRODUCT_NAME)
    app.setApplicationVersion(__version__)

    platform_name = app.platformName()
    if plan.expect_qpa and platform_name != plan.expect_qpa:
        raise SystemExit(
            f"expected Qt QPA platform {plan.expect_qpa!r}, got {platform_name!r}"
        )

    unhandled_failed = {"value": False}
    previous_excepthook = sys.excepthook

    def _excepthook(exc_type, exc_value, exc_tb) -> None:
        unhandled_failed["value"] = True
        LOG.error("unhandled Qt exception", exc_info=(exc_type, exc_value, exc_tb))
        previous_excepthook(exc_type, exc_value, exc_tb)

    sys.excepthook = _excepthook
    LOG.info(
        "start %s %s (Qt/%s), python %s on %s, profile %s, CAN ID 0x%03X",
        PRODUCT_NAME,
        __version__,
        platform_name,
        sys.version.split()[0],
        sys.platform,
        plan.profile,
        plan.can_id,
    )

    window = DashboardMainWindow(plan)
    install_rom_plugin(window)
    install_agent_plugin(window)
    signal_poll = _install_close_signals(app, window)

    try:
        if plan.smoke_test:
            window.hide()
            QTimer.singleShot(1500, app.quit)
            app.exec()
            completed = window.completed_groups()
            window.shutdown()
            return dashboard_cli.evaluate_smoke_result(
                unhandled_failed=unhandled_failed["value"],
                completed_groups=completed,
            )
        window.show()
        code = app.exec()
        window.shutdown()
        return int(code)
    finally:
        signal_poll.stop()
        sys.excepthook = previous_excepthook
        if owns_app:
            app.processEvents()
