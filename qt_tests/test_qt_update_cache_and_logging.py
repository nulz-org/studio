"""Offscreen PySide6 tests for background catalog cancel logging and post-update cache pruning."""

from __future__ import annotations

import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from nulz.plugins.catalog import CatalogEntry, PluginCatalogCancelledError
from nulz.qt_ui import _shell_updates_helpers as helpers
from nulz.qt_ui.launch import _schedule_post_update_cache_prune
from nulz.qt_ui.shell import DashboardMainWindow
from qt_tests._qt_workbench_helpers import ensure_qt_app, make_plan


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []
        self.formatted: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.formatted.append(self.format(record))


def _make_installed_plugin_dir(plugins_dir: Path, plugin_id: str = "acme.demo") -> Path:
    plugin_dir = plugins_dir / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.toml").write_text(
        f'[plugin]\nid = "{plugin_id}"\nname = "Acme Demo"\nversion = "1.0.0"\n'
        'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n',
        encoding="utf-8",
    )
    return plugin_dir


class QtUpdateCacheAndCancelLoggingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_qt_app()

    def _capture_helper_logs(self) -> tuple[_ListLogHandler, int]:
        handler = _ListLogHandler()
        prev_level = helpers.LOG.level
        helpers.LOG.setLevel(logging.DEBUG)
        helpers.LOG.addHandler(handler)
        return handler, prev_level

    def _release_helper_logs(self, handler: _ListLogHandler, prev_level: int) -> None:
        helpers.LOG.removeHandler(handler)
        helpers.LOG.setLevel(prev_level)

    def test_cancelled_background_plugin_check_logs_single_line_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp) / "plugins"
            _make_installed_plugin_dir(plugins_dir)

            # 1. Cancellation raised during remote catalog refresh (including multi-line detail).
            class _CancellingRefresherService:
                urlopen_fn = None

                def refresh_remote_entries(self, **_kw: object) -> tuple[CatalogEntry, ...]:
                    raise PluginCatalogCancelledError("Remote catalog check cancelled\nby close")

            handler, prev_level = self._capture_helper_logs()
            try:
                res = helpers._run_background_plugin_check(
                    plugins_dir=plugins_dir,
                    catalog_svc=_CancellingRefresherService(),
                    host_api="1.0",
                    include_pre=False,
                    cancel_ev=threading.Event(),
                    etag_cache=None,
                    skipped_plugins={},
                )
            finally:
                self._release_helper_logs(handler, prev_level)

            self.assertIsNone(res)
            self.assertEqual(len(handler.records), 1)
            rec = handler.records[0]
            self.assertEqual(rec.levelno, logging.DEBUG)
            self.assertIsNone(rec.exc_info)
            self.assertEqual(len(handler.formatted[0].splitlines()), 1)
            self.assertNotIn("Traceback", handler.formatted[0])
            self.assertIn("background plugin update check cancelled:", handler.formatted[0])
            self.assertIn("Remote catalog check cancelled by close", handler.formatted[0])

            # 2. Cancellation raised inside check_plugin_updates with empty error message.
            class _LocalCatalogService:
                urlopen_fn = None

                def load_entries(
                    self,
                    *,
                    include_prereleases: bool = False,
                ) -> tuple[CatalogEntry, ...]:
                    del include_prereleases
                    return ()

            handler2, prev_level2 = self._capture_helper_logs()
            try:
                with mock.patch.object(
                    helpers,
                    "check_plugin_updates",
                    side_effect=PluginCatalogCancelledError(""),
                ):
                    res2 = helpers._run_background_plugin_check(
                        plugins_dir=plugins_dir,
                        catalog_svc=_LocalCatalogService(),
                        host_api="1.0",
                        include_pre=False,
                        cancel_ev=threading.Event(),
                        etag_cache=None,
                        skipped_plugins={},
                    )
            finally:
                self._release_helper_logs(handler2, prev_level2)

            self.assertIsNone(res2)
            self.assertEqual(len(handler2.records), 1)
            self.assertIsNone(handler2.records[0].exc_info)
            self.assertEqual(
                handler2.formatted[0],
                "DEBUG background plugin update check cancelled",
            )

            # 3. Unexpected failures continue to emit full traceback diagnostics.
            handler3, prev_level3 = self._capture_helper_logs()
            try:
                with mock.patch.object(
                    helpers,
                    "check_plugin_updates",
                    side_effect=RuntimeError("boom"),
                ):
                    res3 = helpers._run_background_plugin_check(
                        plugins_dir=plugins_dir,
                        catalog_svc=_LocalCatalogService(),
                        host_api="1.0",
                        include_pre=False,
                        cancel_ev=threading.Event(),
                        etag_cache=None,
                        skipped_plugins={},
                    )
            finally:
                self._release_helper_logs(handler3, prev_level3)

            self.assertIsNone(res3)
            self.assertEqual(len(handler3.records), 1)
            self.assertIsNotNone(handler3.records[0].exc_info)
            self.assertIn("Traceback", handler3.formatted[0])
            self.assertIn("RuntimeError: boom", handler3.formatted[0])

    def test_schedule_post_update_cache_prune_respects_gates_and_runs_in_background(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            win = DashboardMainWindow(make_plan(settings_path))
            try:
                self.app.processEvents()

                # Offscreen and unpackaged runs never schedule cache pruning.
                self.assertIsNone(
                    _schedule_post_update_cache_prune(
                        win,
                        smoke_test=False,
                        platform_name="offscreen",
                        delay_ms=0,
                    )
                )
                with mock.patch("nulz._updater_install.is_packaged_app", return_value=True):
                    self.assertIsNone(
                        _schedule_post_update_cache_prune(
                            win,
                            smoke_test=True,
                            platform_name="cocoa",
                            delay_ms=0,
                        )
                    )

                    # Packaged non-headless run schedules timer and runs prune_fn off GUI thread.
                    ran = threading.Event()
                    worker_threads: list[str] = []

                    def _fake_prune() -> None:
                        worker_threads.append(threading.current_thread().name)
                        ran.set()

                    timer = _schedule_post_update_cache_prune(
                        win,
                        smoke_test=False,
                        platform_name="cocoa",
                        delay_ms=1,
                        prune_fn=_fake_prune,
                    )
                    self.assertIsNotNone(timer)
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and not ran.is_set():
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertTrue(ran.is_set())
                    self.assertEqual(worker_threads, ["nulz-update-cache-prune"])

                    # Closed window skips spawning prune thread when timer fires.
                    ran_closed = threading.Event()
                    win.closed = True
                    timer_closed = _schedule_post_update_cache_prune(
                        win,
                        smoke_test=False,
                        platform_name="windows",
                        delay_ms=1,
                        prune_fn=ran_closed.set,
                    )
                    self.assertIsNotNone(timer_closed)
                    for _ in range(10):
                        self.app.processEvents()
                        time.sleep(0.005)
                    self.assertFalse(ran_closed.is_set())
                    win.closed = False

                    # Partial deletion failure retries up to retry_count until nothing remains.
                    attempts: list[int] = []
                    done_retry = threading.Event()

                    def _flaky_prune() -> None:
                        attempts.append(len(attempts) + 1)
                        if len(attempts) >= 2:
                            done_retry.set()

                    timer_retry = _schedule_post_update_cache_prune(
                        win,
                        smoke_test=False,
                        platform_name="windows",
                        delay_ms=1,
                        prune_fn=_flaky_prune,
                        has_remaining_fn=lambda: len(attempts) < 2,
                        retry_count=2,
                        retry_delay_s=0.01,
                    )
                    self.assertIsNotNone(timer_retry)
                    deadline_r = time.monotonic() + 3.0
                    while time.monotonic() < deadline_r and not done_retry.is_set():
                        self.app.processEvents()
                        time.sleep(0.01)
                    self.assertEqual(attempts, [1, 2])

                    # Persistent lock stops cleanly after 1 + retry_count attempts.
                    locked_attempts: list[int] = []
                    exhausted = threading.Event()

                    def _always_locked_prune() -> None:
                        locked_attempts.append(len(locked_attempts) + 1)
                        if len(locked_attempts) >= 3:
                            exhausted.set()

                    timer_locked = _schedule_post_update_cache_prune(
                        win,
                        smoke_test=False,
                        platform_name="windows",
                        delay_ms=1,
                        prune_fn=_always_locked_prune,
                        has_remaining_fn=lambda: True,
                        retry_count=2,
                        retry_delay_s=0.01,
                    )
                    self.assertIsNotNone(timer_locked)
                    deadline_l = time.monotonic() + 3.0
                    while time.monotonic() < deadline_l and not exhausted.is_set():
                        self.app.processEvents()
                        time.sleep(0.01)
                    time.sleep(0.05)
                    self.assertEqual(locked_attempts, [1, 2, 3])
            finally:
                win.shutdown()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
