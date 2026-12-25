# -*- coding: utf-8 -*-
"""在隔离的目录和记录器中验证日志行为。"""

import io
import logging
import os
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cooppeek.core import logging as app_logging
from cooppeek.core.constants import APP_ID


def record(message):
    return logging.LogRecord(app_logging.LOGGER_NAME, logging.INFO, __file__, 1, message, (), None)


class FileHandlerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.today = date(2026, 1, 15)
        clock = patch.object(app_logging, "date")
        self.addCleanup(clock.stop)
        self.clock = clock.start()
        self.clock.today.return_value = self.today

    def make_handler(self, **kwargs):
        handler = app_logging.DateRotatingFileHandler(str(self.directory), **kwargs)
        self.addCleanup(handler.close)
        return handler

    def test_daily_switch_sends_utf8_records_to_separate_process_files(self):
        handler = self.make_handler()
        first = Path(handler.baseFilename)
        handler.emit(record("旧的一天"))
        self.clock.today.return_value = self.today + timedelta(days=1)
        handler.emit(record("新的一天"))
        second = Path(handler.baseFilename)
        self.assertEqual(first.name, "app_20260115_pid%d.log" % os.getpid())
        self.assertEqual(second.name, "app_20260116_pid%d.log" % os.getpid())
        self.assertEqual(first.read_text(encoding="utf-8"), "旧的一天\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "新的一天\n")

    def test_size_rotation_preserves_latest_records_and_respects_backup_limit(self):
        handler = self.make_handler(max_bytes=20, backup_count=1)
        # 每条记录各占一个文件，以三次写入验证最老的备份被淘汰。
        for message in ("first-record", "second-record", "third-record"):
            handler.emit(record(message))
        active = Path(handler.baseFilename)
        self.assertEqual(active.read_text(encoding="utf-8"), "third-record\n")
        backup = active.with_suffix(".log.1")
        self.assertEqual(backup.read_text(encoding="utf-8"), "second-record\n")
        self.assertCountEqual(self.directory.iterdir(), [active, backup])

    def seed(self, name, size=1, mtime=100):
        path = self.directory / name
        path.write_bytes(b"x" * size)
        os.utime(path, (mtime, mtime))
        return path

    def test_retention_uses_date_in_name_and_leaves_unmanaged_files(self):
        expired = self.seed("app_20260110_pid1.log.1", mtime=300)
        boundary = self.seed("app_20260111_pid1.log", mtime=100)
        invalid_date = self.seed("app_20260230_pid1.log")
        unrelated = self.seed("notes.log")
        directory = self.directory / "app_20260110_pid2.log"
        directory.mkdir()
        self.make_handler()
        self.assertFalse(expired.exists())
        for path in (boundary, invalid_date, unrelated, directory):
            self.assertTrue(path.exists(), path)

    def test_count_and_total_size_limits_prune_oldest_while_protecting_active_log(self):
        for keep_files, keep_bytes in ((2, 100), (100, 4)):
            with self.subTest(keep_files=keep_files, keep_bytes=keep_bytes):
                old = self.seed("app_20260114_pid1.log", size=4, mtime=100)
                new = self.seed("app_20260114_pid2.log.1", size=4, mtime=200)
                # 让当前进程的活动文件比其他文件更旧，验证淘汰时仍保留它。
                active = self.seed("app_20260115_pid%d.log" % os.getpid(), size=1, mtime=50)
                with (
                    patch.object(app_logging, "_KEEP_FILES", keep_files),
                    patch.object(app_logging, "_KEEP_TOTAL_BYTES", keep_bytes),
                ):
                    handler = self.make_handler()
                    handler.close()
                self.assertTrue(active.is_file())
                self.assertFalse(old.exists())
                self.assertEqual(new.exists(), keep_bytes == 100)

    def test_diagnostic_zip_budget_is_independent_of_log_budget(self):
        old = self.seed("%s-diag-old.zip" % APP_ID, mtime=100)
        latest = self.seed("%s-diag-latest.zip" % APP_ID, mtime=200)
        unrelated = self.seed("other-diag.zip")
        with patch.object(app_logging, "_KEEP_DIAGS", 1):
            handler = self.make_handler()
        self.assertFalse(old.exists())
        self.assertTrue(latest.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(Path(handler.baseFilename).exists())


class HandlerTests(unittest.TestCase):
    def test_queue_filters_records_and_drains_newest_in_fifo_order(self):
        with self.assertRaises(ValueError):
            app_logging.BoundedLogQueueHandler(0)
        handler = app_logging.BoundedLogQueueHandler(2)
        self.addCleanup(handler.close)
        handler.addFilter(lambda entry: entry.msg != "ignore")
        for entry in (record("first"), record("second"), record("third")):
            self.assertTrue(handler.handle(entry))
        self.assertFalse(handler.handle(record("ignore")))
        self.assertEqual(handler.drain(0), [])
        self.assertEqual([entry.msg for entry in handler.drain(1)], ["second"])
        self.assertEqual([entry.msg for entry in handler.drain()], ["third"])
        self.assertEqual(handler.drain(), [])

    def test_stream_tolerates_closed_or_unwritable_output(self):
        stream = Mock()
        stream.write.side_effect = OSError
        stream.flush.side_effect = ValueError
        handler = app_logging.SafeStreamHandler(stream)
        self.addCleanup(handler.close)
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            handler.emit(record("console"))
            handler.flush()
        stream.write.assert_called_once()
        stream.flush.assert_called_once_with()
        self.assertEqual(stderr.getvalue(), "")

    def test_masks_secrets_at_length_boundaries(self):
        for secret, expected in (
            (None, "****"),
            ("a" * 8, "****"),
            ("a" * 7 + "yz", "****yz"),
            ("a" * 22 + "yz", "****yz"),
            ("abcd" + "x" * 17 + "wxyz", "abcd****wxyz"),
        ):
            with self.subTest(secret=secret):
                self.assertEqual(app_logging.mask_secret(secret), expected)
        self.assertEqual(app_logging.mask_secret("a" * 24 + "z", keep=0), "a****z")
        self.assertEqual(app_logging.mask_secret("a" * 25, keep=13), "****")


class LoggerSetupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        # 独立记录器不会改变其他模块正在使用的同名全局日志实例。
        self.logger = logging.Logger(app_logging.LOGGER_NAME)
        self.console = io.StringIO()
        for patcher in (
            patch.object(app_logging, "_initialized", False),
            patch.object(app_logging.logging, "getLogger", return_value=self.logger),
            patch.object(sys, "stdout", self.console),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.close_handlers)

    def close_handlers(self):
        for handler in self.logger.handlers[:]:
            self.logger.removeHandler(handler)
            handler.close()

    def test_lazy_setup_then_reconfigure_keeps_handlers_and_explicit_level(self):
        with patch.object(app_logging, "logs_dir", return_value=str(self.directory)) as logs_dir:
            self.assertIs(app_logging.get_logger(), self.logger)
            self.assertEqual(self.logger.level, logging.INFO)
            handlers = self.logger.handlers[:]
            self.assertEqual(len(handlers), 2)
            self.assertFalse(self.logger.propagate)
            self.assertIs(app_logging.setup_logger({"logs": {"level": " DEBUG "}}), self.logger)
            self.assertIs(app_logging.get_logger(), self.logger)
            self.assertEqual(self.logger.level, logging.DEBUG)
            self.assertEqual(self.logger.handlers, handlers)
            self.logger.debug("调试消息")
            app_logging.setup_logger({"logs": {"level": False}})
            self.assertEqual(self.logger.level, logging.INFO)
        logs_dir.assert_called_once_with()
        self.assertIn("调试消息", self.console.getvalue())
        log_files = list(self.directory.glob("*.log"))
        self.assertEqual(len(log_files), 1)
        self.assertIn("调试消息", log_files[0].read_text(encoding="utf-8"))

    def test_file_setup_failure_keeps_console_logging(self):
        with (
            patch.object(app_logging, "logs_dir", side_effect=OSError),
            patch.object(app_logging, "_bootstrap_note") as note,
        ):
            app_logging.setup_logger()
            self.logger.warning("控制台仍然可用")
        note.assert_called_once()
        self.assertEqual(len(self.logger.handlers), 1)
        self.assertIn("控制台仍然可用", self.console.getvalue())

    def test_windowed_mode_works_without_stdout_or_log_directory(self):
        with (
            patch.object(sys, "stdout", None),
            patch.object(app_logging, "logs_dir", return_value=None),
            patch.object(app_logging, "_bootstrap_note") as note,
        ):
            self.assertIs(app_logging.setup_logger(), self.logger)
        note.assert_called_once()
        self.assertEqual(self.logger.handlers, [])


class ExceptionHookTests(unittest.TestCase):
    def setUp(self):
        self.log = Mock()
        self.original = Mock()
        # 补丁退出时恢复进程的两个钩子，避免影响其他测试。
        for patcher in (
            patch.object(sys, "excepthook", sys.excepthook),
            patch.object(threading, "excepthook", threading.excepthook),
            patch.object(app_logging, "_original_excepthook", self.original),
            patch.object(app_logging, "get_logger", return_value=self.log),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_main_hook_logs_exception_and_notifies_callback(self):
        callback = Mock()
        exc = RuntimeError("模拟异常")
        app_logging.install_excepthooks("CoopPeek", callback)
        sys.excepthook(RuntimeError, exc, None)
        callback.assert_called_once_with("CoopPeek", app_logging.APP_ERROR_TEXT)
        self.assertEqual(self.log.error.call_args.kwargs["exc_info"], (RuntimeError, exc, None))
        self.original.assert_not_called()

    def test_keyboard_interrupt_delegates_to_original_hook(self):
        callback = Mock()
        exc = KeyboardInterrupt()
        app_logging.install_excepthooks("CoopPeek", callback)
        sys.excepthook(KeyboardInterrupt, exc, None)
        self.original.assert_called_once_with(KeyboardInterrupt, exc, None)
        callback.assert_not_called()
        self.log.error.assert_not_called()

    def test_failed_notification_falls_back_to_stdout(self):
        stdout = io.StringIO()
        app_logging.install_excepthooks("CoopPeek", Mock(side_effect=RuntimeError))
        with patch.object(sys, "stdout", stdout):
            sys.excepthook(ValueError, ValueError(), None)
        self.assertEqual(stdout.getvalue(), app_logging.APP_ERROR_TEXT + "\n")

    def test_thread_hook_bypasses_ui_and_ignores_system_exit(self):
        callback = Mock()
        app_logging.install_excepthooks("CoopPeek", callback)
        exc = RuntimeError("模拟线程异常")
        worker = threading.Thread(name="test-worker")
        args = SimpleNamespace(
            exc_type=RuntimeError, exc_value=exc, exc_traceback=None, thread=worker
        )
        threading.excepthook(args)
        args.exc_type, args.exc_value = SystemExit, SystemExit()
        threading.excepthook(args)
        self.log.error.assert_called_once()
        self.assertEqual(self.log.error.call_args.args[1], "test-worker")
        self.assertEqual(self.log.error.call_args.kwargs["exc_info"], (RuntimeError, exc, None))
        callback.assert_not_called()
