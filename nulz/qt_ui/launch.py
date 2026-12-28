"""PySide6 application launch, signal handling, and --smoke-test / --expect-qpa harness."""

from __future__ import annotations

import contextlib
import ctypes
import importlib
import signal
import sys
import threading
import uuid
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, qVersion
from PySide6.QtWidgets import QApplication

from nulz import BUNDLE_IDENTIFIER, PRODUCT_NAME, PRODUCT_SLUG, __version__
from nulz import analytics as dashboard_analytics
from nulz import cli as dashboard_cli
from nulz import logfile as dashboard_log
from nulz import settings as dashboard_settings
from nulz.qt_ui.agent import install_agent_plugin
from nulz.qt_ui.icons import render_app_icon
from nulz.qt_ui.rom import install_rom_plugin
from nulz.qt_ui.shell import DashboardMainWindow

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType, TracebackType

LOG = dashboard_log.logger()
CLOSE_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_MACOS_AX_FIX_QT_VERSION: tuple[int, int, int] = (6, 12, 1)
_MACOS_AX_GUARD_STATE: dict[str, object] = {"installed": False, "imp": None}


def _parse_qt_version(raw: str) -> tuple[int, int, int] | None:
    parts = (raw or "").strip().split(".")
    if len(parts) < 2:
        return None
    nums: list[int] = []
    for part in parts[:3]:
        digits = ""
        for ch in part:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            return None
        nums.append(int(digits))
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def _swizzle_macos_ax_selected_children() -> bool:
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.class_getInstanceMethod.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    objc.class_getInstanceMethod.restype = ctypes.c_void_p
    objc.method_setImplementation.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    objc.method_setImplementation.restype = ctypes.c_void_p

    cls = objc.objc_getClass(b"QMacAccessibilityElement")
    method = (
        objc.class_getInstanceMethod(cls, objc.sel_registerName(b"accessibilitySelectedChildren"))
        if cls
        else None
    )
    if not method:
        return False

    imp_proto = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    imp_cb = imp_proto(lambda _self, _cmd: None)
    _MACOS_AX_GUARD_STATE["imp"] = imp_cb
    objc.method_setImplementation(method, ctypes.cast(imp_cb, ctypes.c_void_p))
    return True


def _install_macos_qt_accessibility_guard(
    platform_name: str,
    *,
    qt_version: str | None = None,
) -> bool:
    """Guard against QTBUG-149612 UAF crash in macOS Qt < 6.12.1 Cocoa accessibility.

    ``-[QMacAccessibilityElement accessibilitySelectedChildren]`` dereferences freed
    ``QAccessibleInterface`` pointers when macOS AX clients query item views.
    Returning ``nil`` from that single selector preserves all other accessibility
    functionality while preventing SIGSEGV until Qt 6.12.1+ ships.
    """
    if sys.platform != "darwin" or (platform_name or "").strip().lower() != "cocoa":
        return False
    ver_str = qVersion() if qt_version is None else qt_version
    parsed = _parse_qt_version(ver_str)
    if parsed is None or parsed >= _MACOS_AX_FIX_QT_VERSION:
        return False
    if _MACOS_AX_GUARD_STATE["installed"]:
        return True
    try:
        installed = _swizzle_macos_ax_selected_children()
    except (OSError, AttributeError, TypeError, ValueError):
        LOG.debug("could not install macOS Qt accessibility guard", exc_info=True)
        return False
    if installed:
        _MACOS_AX_GUARD_STATE["installed"] = True
        LOG.debug("installed macOS Qt %s accessibilitySelectedChildren guard", ver_str)
    return installed


def _install_close_signals(app: QApplication, window: DashboardMainWindow) -> QTimer:
    """Poll Python signal delivery from the Qt event loop so SIGINT/SIGTERM close cleanly."""
    requested = {"close": False}

    def _handler(_signum: int, _frame: FrameType | None) -> None:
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


def _set_windows_app_user_model_id() -> None:
    """Bind the Windows taskbar identity so Windows never falls back to the stock Python icon."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(AttributeError, OSError):
        shell32 = getattr(getattr(ctypes, "windll", None), "shell32", None)
        if shell32 is not None:
            shell32.SetCurrentProcessExplicitAppUserModelID(BUNDLE_IDENTIFIER)


def _acquire_application() -> tuple[QApplication, bool]:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing, False
    with contextlib.suppress(AttributeError, RuntimeError):
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    return QApplication([sys.argv[0]]), True


def _run_smoke_test(
    app: QApplication,
    window: DashboardMainWindow,
    unhandled_failed: dict[str, bool],
) -> int:
    # Verify dynamically so frozen PyInstaller bundles fail smoke test
    # if plugin-facing SDK modules are omitted from hiddenimports.
    for mod_name in (
        "nulz_studio_sdk",
        "nulz_telemetry",
        "posthog",
        "nulz.analytics",
        "nulz.telemetry",
        "nulz.protocols.uds",
        "nulz.transport.isotp",
    ):
        importlib.import_module(mod_name)
    window.hide()
    QTimer.singleShot(1500, app.quit)
    app.exec()
    completed = window.completed_groups()
    window.shutdown()
    return dashboard_cli.evaluate_smoke_result(
        unhandled_failed=unhandled_failed["value"],
        completed_groups=completed,
    )


def _configure_app_identity(app: QApplication, *, platform: str | None = None) -> None:
    """Configure Qt app metadata without triggering duplicated window title suffixes on Windows."""
    plat = sys.platform if platform is None else platform
    app.setApplicationName(PRODUCT_NAME)
    # On Windows and X11/Wayland, Qt appends " - <applicationDisplayName>" to top-level window
    # titles whenever the title does not end with applicationDisplayName. Because the main window
    # title already includes "<PRODUCT_NAME> v<version>", clear applicationDisplayName outside
    # macOS (where Cocoa ignores it for window titles and uses it for the application menu).
    app.setApplicationDisplayName(PRODUCT_NAME if plat == "darwin" else "")
    app.setApplicationVersion(__version__)


def _configure_early_analytics(
    plan: dashboard_cli.LaunchDashboard,
) -> tuple[dashboard_analytics.AnalyticsClient, str, bool]:
    preloaded = dashboard_settings.load(plan.settings)
    generated_id = not bool(preloaded.telemetry_id)
    telemetry_id = preloaded.telemetry_id or str(uuid.uuid4())
    log_dir = (
        None
        if plan.smoke_test
        else dashboard_log.log_directory(PRODUCT_NAME, PRODUCT_SLUG, log_file=plan.log_file)
    )
    client = dashboard_analytics.configure(
        distinct_id=telemetry_id,
        enabled=bool(preloaded.telemetry_enabled),
        theme=preloaded.theme,
        unit_system=preloaded.unit_system,
        smoke_test=plan.smoke_test,
        spool_path=(None if log_dir is None else log_dir / dashboard_analytics.SPOOL_FILE_NAME),
    )
    if log_dir is not None:
        client.enable_faulthandler(log_dir / dashboard_analytics.CRASH_LOG_NAME)
    return client, telemetry_id, generated_id


def _record_app_started(
    window: DashboardMainWindow,
    plan: dashboard_cli.LaunchDashboard,
    client: dashboard_analytics.AnalyticsClient,
    *,
    telemetry_id: str,
    persist_id: bool,
) -> None:
    s = window.controller.settings
    if persist_id and not plan.smoke_test and not s.telemetry_id:
        window.controller.store_settings(telemetry_id=telemetry_id)
    if plan.smoke_test:
        return
    ws = window.workspace
    plugin_ids = list(window.plugin_host.loaded_plugin_ids())
    client.track(
        "app_started",
        {
            "mode": "demo" if plan.demo else "gui",
            "plugin_count": len(plugin_ids),
            "official_plugins": dashboard_analytics.filter_official_plugins(plugin_ids),
            "ui_rate": s.ui_rate,
            "ui_scale": s.ui_scale,
            "update_channel": s.update_channel,
            "tab_count": len(ws.tabs),
            "widget_count": sum(len(tab.widgets) for tab in ws.tabs),
        },
    )


def _record_app_closed(
    window: DashboardMainWindow | None,
    plan: dashboard_cli.LaunchDashboard,
    client: dashboard_analytics.AnalyticsClient,
    *,
    unhandled_failed: bool,
) -> None:
    if window is not None and not plan.smoke_test:
        ws = window.workspace
        client.track(
            "app_closed",
            {
                "session_duration_sec": client.session_duration_sec,
                "tab_count": len(ws.tabs),
                "widget_count": sum(len(tab.widgets) for tab in ws.tabs),
                "had_unhandled_error": unhandled_failed or client.had_unhandled_error,
            },
        )


def _install_qt_excepthooks(unhandled_failed: dict[str, bool]) -> Callable[[], None]:
    previous_excepthook = sys.excepthook
    previous_thread_excepthook = threading.excepthook

    def _excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        unhandled_failed["value"] = True
        LOG.error("unhandled Qt exception", exc_info=(exc_type, exc_value, exc_tb))
        dashboard_analytics.capture_exception(
            (exc_type, exc_value, exc_tb),
            source="qt",
            handled=False,
        )
        previous_excepthook(exc_type, exc_value, exc_tb)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        unhandled_failed["value"] = True
        name = args.thread.name if args.thread is not None else "unknown"
        if args.exc_value is not None:
            LOG.error(
                "unhandled exception in thread %s",
                name,
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
            dashboard_analytics.capture_exception(
                (args.exc_type, args.exc_value, args.exc_traceback),
                source="thread",
                handled=False,
            )
        previous_thread_excepthook(args)

    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook

    def _restore() -> None:
        sys.excepthook = previous_excepthook
        threading.excepthook = previous_thread_excepthook

    return _restore


class _LaunchShutdownGuard:
    """Coordinate idempotent window shutdown, aboutToQuit flush, and final teardown."""

    def __init__(
        self,
        plan: dashboard_cli.LaunchDashboard,
        analytics_client: dashboard_analytics.AnalyticsClient,
        unhandled_failed: dict[str, bool],
    ) -> None:
        self._plan = plan
        self._analytics_client = analytics_client
        self._unhandled_failed = unhandled_failed
        self.window: DashboardMainWindow | None = None
        self._app_closed_sent = False
        self._about_to_quit_connected = False
        self._about_to_quit_flushed = False

    def connect_about_to_quit(self, app: QApplication) -> None:
        if self._plan.smoke_test or self._about_to_quit_connected:
            return
        app.aboutToQuit.connect(self.on_about_to_quit)
        self._about_to_quit_connected = True

    def _emit_app_closed_once(self) -> None:
        if self._app_closed_sent:
            return
        self._app_closed_sent = True
        _record_app_closed(
            self.window,
            self._plan,
            self._analytics_client,
            unhandled_failed=self._unhandled_failed["value"],
        )

    def on_about_to_quit(self) -> None:
        if self.window is not None:
            try:
                self.window.shutdown()
            except Exception:
                LOG.exception("window shutdown failed during aboutToQuit")
        try:
            self._emit_app_closed_once()
            self._analytics_client.flush(
                timeout_seconds=dashboard_analytics.DEFAULT_SHUTDOWN_DRAIN_TIMEOUT_SECONDS
            )
            self._about_to_quit_flushed = True
        except Exception:
            LOG.exception("analytics flush failed during aboutToQuit")

    def finalize(
        self,
        app: QApplication,
        *,
        owns_app: bool,
        restore_hooks: Callable[[], None],
    ) -> None:
        if self._about_to_quit_connected:
            self._about_to_quit_connected = False
            with contextlib.suppress(RuntimeError, TypeError):
                app.aboutToQuit.disconnect(self.on_about_to_quit)
        try:
            if self.window is not None:
                self.window.shutdown()
        finally:
            try:
                self._emit_app_closed_once()
            finally:
                try:
                    dashboard_analytics.shutdown(
                        drain_timeout_seconds=0.0 if self._about_to_quit_flushed else None
                    )
                finally:
                    restore_hooks()
                    if owns_app:
                        app.processEvents()


def launch_qt(plan: dashboard_cli.LaunchDashboard) -> int:
    """Start the PySide6 workbench window for ``plan`` and return its exit code."""
    _set_windows_app_user_model_id()
    app, owns_app = _acquire_application()
    _configure_app_identity(app)
    with contextlib.suppress(RuntimeError):
        app.setWindowIcon(render_app_icon())

    platform_name = app.platformName()
    if plan.expect_qpa is not None and plan.expect_qpa not in {"", platform_name}:
        raise SystemExit(f"expected Qt QPA platform {plan.expect_qpa!r}, got {platform_name!r}")
    _install_macos_qt_accessibility_guard(platform_name)

    unhandled_failed = {"value": False}
    restore_hooks = _install_qt_excepthooks(unhandled_failed)
    analytics_client, telemetry_id, generated_id = _configure_early_analytics(plan)
    LOG.info(
        "start %s %s (Qt/%s), python %s on %s",
        PRODUCT_NAME,
        __version__,
        platform_name,
        sys.version.split()[0],
        sys.platform,
    )

    guard = _LaunchShutdownGuard(plan, analytics_client, unhandled_failed)
    try:
        window = DashboardMainWindow(plan)
        guard.window = window
        install_rom_plugin(window)
        install_agent_plugin(window)
        window.plugin_host.load_ui(window)
        window.mount_plugin_ui_contributions()
        window.restore_saved_dock_layout()
        guard.connect_about_to_quit(app)
        signal_poll = _install_close_signals(app, window)
        try:
            _record_app_started(
                window,
                plan,
                analytics_client,
                telemetry_id=telemetry_id,
                persist_id=generated_id,
            )
            if plan.smoke_test:
                return _run_smoke_test(app, window, unhandled_failed)
            window.show()
            code = app.exec()
            window.shutdown()
            return int(code)
        finally:
            signal_poll.stop()
    finally:
        guard.finalize(app, owns_app=owns_app, restore_hooks=restore_hooks)
