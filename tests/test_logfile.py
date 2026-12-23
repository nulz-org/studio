import contextlib
import io
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from nulz import logfile


def _raise_exc(exc: BaseException) -> None:
    raise exc


class _FakeRoot:
    report_callback_exception: Any = None


def files(log):
    """Return the file handlers of a logger, ignoring handlers of the runner."""
    return [
        handler
        for handler in log.handlers
        if isinstance(handler, logging.FileHandler)
        and not type(handler).__module__.startswith("_pytest.")
    ]


class DefaultPathTest(unittest.TestCase):
    def test_macos_keeps_the_log_beside_the_settings_file(self):
        path = logfile.default_path(
            "nulz",
            "nulz",
            platform="darwin",
            environ={"HOME": "/Users/operator"},
        )
        self.assertEqual(
            path,
            Path("/Users/operator/Library/Application Support/nulz/nulz.log"),
        )

    def test_windows_keeps_the_log_beside_the_settings_file(self):
        path = logfile.default_path(
            "nulz",
            "nulz",
            platform="win32",
            environ={"HOME": "/home/operator", "APPDATA": "/profile/Roaming"},
        )
        self.assertEqual(
            path,
            Path("/profile/Roaming/nulz/nulz.log"),
        )


class LogFileTest(unittest.TestCase):
    def setUp(self):
        self.close()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "logs" / logfile.FILE_NAME
        self.addCleanup(self.close)
        hooks = (sys.excepthook, threading.excepthook)
        self.addCleanup(self.restore, hooks)

    def close(self):
        logfile.set_level(logging.INFO)
        for log in (logfile.logger(), logfile.flasher_logger()):
            for handler in tuple(log.handlers):
                log.removeHandler(handler)
                handler.close()
            log.addHandler(logging.NullHandler())

    def restore(self, hooks):
        sys.excepthook, threading.excepthook = hooks

    def test_a_silent_logger_writes_nothing_before_a_file_is_configured(self):
        log = logfile.logger()
        self.assertEqual(files(log), [])
        log.info("dropped")
        self.assertFalse(self.path.exists())

    def test_the_configured_file_records_the_line_and_its_level(self):
        log = logfile.configure(self.path)
        log.info("start %s", "8.2.2")
        log.error("source error: no device")
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("INFO start 8.2.2", text)
        self.assertIn("ERROR source error: no device", text)

    def test_rotation_bounds_the_log_to_the_file_and_its_backups(self):
        log = logfile.configure(self.path, max_bytes=1024, backup_count=2)
        for index in range(400):
            log.info("event %04d with enough text to fill the file", index)
        written = sorted(self.path.parent.iterdir())
        self.assertEqual(
            [entry.name for entry in written],
            [
                logfile.FILE_NAME,
                logfile.FILE_NAME + ".1",
                logfile.FILE_NAME + ".2",
            ],
        )
        total = sum(entry.stat().st_size for entry in written)
        self.assertLess(total, 3 * 1024 + 1024)

    def test_a_file_that_cannot_be_opened_leaves_the_logger_silent(self):
        blocked = Path(self.directory.name) / "blocked"
        blocked.write_text("not a directory\n", encoding="utf-8")
        log = logfile.configure(blocked / "sub" / logfile.FILE_NAME)
        self.assertEqual(files(log), [])
        log.error("dropped")

    def test_an_unhandled_exception_of_the_process_reaches_the_file(self):
        log = logfile.configure(self.path)
        logfile.install_hooks(log)
        try:
            _raise_exc(ValueError("torn frame"))
        except ValueError as exc:
            sys.excepthook(type(exc), exc, exc.__traceback__)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("unhandled exception", text)
        self.assertIn("ValueError: torn frame", text)

    def test_an_unhandled_exception_of_a_thread_reaches_the_file(self):
        log = logfile.configure(self.path)
        logfile.install_hooks(log)

        def fail():
            raise RuntimeError("reader stopped")

        thread = threading.Thread(target=fail, name="source")
        thread.start()
        thread.join()
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("unhandled exception in thread source", text)
        self.assertIn("RuntimeError: reader stopped", text)

    def test_a_tk_callback_exception_reaches_the_file(self):
        log = logfile.configure(self.path)
        root = _FakeRoot()
        logfile.install_hooks(log, root)
        try:
            _raise_exc(KeyError("panel"))
        except KeyError as exc:
            root.report_callback_exception(type(exc), exc, exc.__traceback__)
        self.assertIn("KeyError: 'panel'", self.path.read_text(encoding="utf-8"))

    def test_unhandled_process_error_reaches_stderr_without_a_log(self):
        stderr = io.StringIO()
        logfile.install_hooks(logfile.logger())
        with contextlib.redirect_stderr(stderr):
            try:
                _raise_exc(ValueError("visible process error"))
            except ValueError as exc:
                sys.excepthook(type(exc), exc, exc.__traceback__)
        self.assertIn("ValueError: visible process error", stderr.getvalue())

    def test_unhandled_thread_error_reaches_stderr_without_a_log(self):
        stderr = io.StringIO()
        logfile.install_hooks(logfile.logger())

        def fail():
            raise RuntimeError("visible worker error")

        with contextlib.redirect_stderr(stderr):
            worker = threading.Thread(target=fail)
            worker.start()
            worker.join()
        self.assertIn("RuntimeError: visible worker error", stderr.getvalue())

    def test_callback_error_reaches_stderr_when_log_cannot_open(self):
        blocked = Path(self.directory.name) / "blocked"
        blocked.write_text("not a directory\n")
        log = logfile.configure(blocked / logfile.FILE_NAME)
        root = _FakeRoot()
        logfile.install_hooks(log, root)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            try:
                _raise_exc(RuntimeError("visible callback error"))
            except RuntimeError as exc:
                root.report_callback_exception(type(exc), exc, exc.__traceback__)
        self.assertIn("RuntimeError: visible callback error", stderr.getvalue())

    def test_a_process_without_stderr_still_records_the_exception(self):
        log = logfile.configure(self.path)
        errors = logfile.install_hooks(log)
        with mock.patch.object(sys, "stderr", None):
            try:
                _raise_exc(ValueError("no console"))
            except ValueError as exc:
                sys.excepthook(type(exc), exc, exc.__traceback__)
        self.assertTrue(errors.failed)
        self.assertIn("ValueError: no console", self.path.read_text())

    def test_flasher_logger_uses_dedicated_rotating_flasher_log(self):
        self.assertEqual(logfile.FLASHER_FILE_NAME, "flasher.log")
        self.assertEqual(logfile.FLASHER_MAX_BYTES, 2 * 1024 * 1024)
        self.assertEqual(logfile.FLASHER_BACKUP_COUNT, 5)
        flash_path = self.path.with_name(logfile.FLASHER_FILE_NAME)
        main_log = logfile.configure(self.path)
        flog = logfile.configure_flasher(flash_path, max_bytes=1024, backup_count=2)
        try:
            # Delay=True keeps flasher.log absent until a flasher event is emitted.
            self.assertFalse(flash_path.exists())
            flog.info("flasher session started")
            main_log.info("dashboard started")
            self.assertTrue(flash_path.exists())
            self.assertIn("flasher session started", flash_path.read_text(encoding="utf-8"))
            self.assertNotIn("flasher session started", self.path.read_text(encoding="utf-8"))
            self.assertNotIn("dashboard started", flash_path.read_text(encoding="utf-8"))
        finally:
            for handler in tuple(flog.handlers):
                flog.removeHandler(handler)
                handler.close()
            flog.addHandler(logging.NullHandler())

    def test_set_level_updates_main_and_child_loggers_while_keeping_flasher_info(self):
        flash_path = self.path.with_name(logfile.FLASHER_FILE_NAME)
        main_log = logfile.configure(self.path)
        flog = logfile.configure_flasher(flash_path)
        child_log = logging.getLogger(f"{logfile.LOGGER_NAME}.transport.probe")

        main_log.debug("hidden at info")
        child_log.debug("child hidden at info")
        self.assertEqual(self.path.read_text(encoding="utf-8"), "")

        self.assertEqual(logfile.set_level("debug"), logging.DEBUG)
        self.assertEqual(logfile.current_level(), logging.DEBUG)
        self.assertEqual(logfile.flasher_logger().level, logging.DEBUG)
        # Re-fetching logger() must keep DEBUG instead of resetting to INFO.
        logfile.logger().debug("visible main debug")
        child_log.debug("visible child debug")
        logfile.flasher_logger().debug("visible flash debug")
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("DEBUG visible main debug", text)
        self.assertIn("DEBUG visible child debug", text)
        self.assertIn("DEBUG visible flash debug", flash_path.read_text(encoding="utf-8"))

        self.assertEqual(logfile.set_level("error"), logging.ERROR)
        logfile.logger().warning("filtered warning")
        logfile.logger().error("visible error")
        # Flasher audit entries stay at INFO even when main log is ERROR.
        logfile.flasher_logger().info("flash audit step")
        text_after = self.path.read_text(encoding="utf-8")
        self.assertNotIn("filtered warning", text_after)
        self.assertIn("ERROR visible error", text_after)
        self.assertIn("INFO flash audit step", flash_path.read_text(encoding="utf-8"))
        self.assertIs(flog, logfile.flasher_logger())

    def test_log_directory_prefers_explicit_then_active_then_default(self):
        explicit = Path("/custom/diag/app.log")
        self.assertEqual(
            logfile.log_directory("nulz studio", "nulz", log_file=explicit),
            Path("/custom/diag"),
        )
        logfile.configure(self.path)
        self.assertEqual(
            logfile.log_directory("nulz studio", "nulz"),
            self.path.parent,
        )
        # Explicit platform/environ queries must still resolve that platform's default.
        self.assertEqual(
            logfile.log_directory(
                "nulz studio",
                "nulz",
                platform="win32",
                environ={"HOME": "/home/op", "APPDATA": "/profile/Roaming"},
            ),
            Path("/profile/Roaming/nulz studio"),
        )
        # Closing active file handlers immediately clears active log directory detection.
        self.close()
        self.assertEqual(
            logfile.log_directory("nulz studio", "nulz"),
            logfile.default_path("nulz studio", "nulz").parent,
        )


if __name__ == "__main__":
    unittest.main()
