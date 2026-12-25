# -*- coding: utf-8 -*-
"""集中处理日志与异常，不让后台线程依赖界面。"""

import logging
import os
import re
import sys
import threading
from collections import deque
from collections.abc import Callable
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, TextIO, cast

from cooppeek.core.constants import APP_ID
from cooppeek.core.paths import logs_dir

LOGGER_NAME = "cooppeek"
APP_ERROR_TEXT = "程序遇到错误，已写入 logs 目录日志文件"
LOG_NAME_RE = re.compile(r"app_([0-9]{8})_pid([0-9]+)\.log(?:\.[0-9]+)?")
_KEEP_DAYS = 5
_KEEP_FILES = 120
_KEEP_TOTAL_BYTES = 64 * 1024 * 1024
_KEEP_DIAGS = 5
_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}
_init_lock = threading.Lock()
_initialized = False
_original_excepthook = sys.excepthook


def _bootstrap_note(msg: str, *args: Any) -> None:
    # handler 内部不能把清理错误重新送进同一个 logger。
    try:
        if sys.stderr is not None:
            sys.stderr.write("[%s] %s\n" % (LOGGER_NAME, msg % args))
    except Exception:
        pass


class DateRotatingFileHandler(RotatingFileHandler):
    """按进程隔离写入，按天切换并在大小滚动后重新核对总量。"""

    def __init__(
        self, log_dir: str, max_bytes: int = 5 * 1024 * 1024, backup_count: int = 5
    ) -> None:
        self._log_dir = Path(log_dir).absolute()
        self._today = date.today()
        super().__init__(
            self._filename(self._today),
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            errors="backslashreplace",
        )
        self._prune_old()

    def _filename(self, day: date) -> str:
        return str(self._log_dir / ("app_%s_pid%d.log" % (day.strftime("%Y%m%d"), os.getpid())))

    @staticmethod
    def _unlink(path: Path) -> bool:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            _bootstrap_note("清理跳过 %s：%s", path.name, exc)
            return False

    def _prune_old(self) -> None:
        cutoff = self._today - timedelta(days=_KEEP_DAYS - 1)
        logs: list[tuple[float, Path, int, bool]] = []
        diags: list[tuple[float, Path]] = []
        try:
            files = list(self._log_dir.iterdir())
        except OSError as exc:
            _bootstrap_note("无法枚举日志目录：%s", exc)
            return
        for path in files:
            match = LOG_NAME_RE.fullmatch(path.name)
            active = str(path) == self.baseFilename
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if match:
                    try:
                        day = datetime.strptime(match[1], "%Y%m%d").date()
                    except ValueError:
                        continue
                    expired = day < cutoff and not active
                    if expired and self._unlink(path):
                        continue
                    stat = path.stat()
                    logs.append((stat.st_mtime, path, stat.st_size, active or expired))
                elif path.name.startswith("%s-diag-" % APP_ID) and path.suffix == ".zip":
                    diags.append((path.stat().st_mtime, path))
            except OSError:
                continue
        count, total = len(logs), sum(size for _, _, size, _ in logs)
        for _, path, size, protected in sorted(logs):
            if count <= _KEEP_FILES and total <= _KEEP_TOTAL_BYTES:
                break
            if not protected and self._unlink(path):
                count -= 1
                total -= size
        remaining = len(diags)
        for _, path in sorted(diags):
            if remaining <= _KEEP_DIAGS:
                break
            if self._unlink(path):
                remaining -= 1

    def doRollover(self) -> None:
        super().doRollover()
        self._prune_old()

    def emit(self, record: logging.LogRecord) -> None:
        today = date.today()
        if today != self._today:
            try:
                if self.stream is not None:
                    self.stream.close()
                    # 标准库允许空流，重新打开失败时不能保留已关闭的流。
                    self.stream = None  # type: ignore[assignment]
                self.baseFilename = self._filename(today)
                self.stream = self._open()
                self._today = today
                self._prune_old()
            except OSError as exc:
                _bootstrap_note("切换日志文件失败：%s", exc)
                return
        super().emit(record)


if TYPE_CHECKING:
    _StreamHandler = logging.StreamHandler[TextIO]
else:
    # Python 3.10 的运行时类不支持类型参数。
    _StreamHandler = logging.StreamHandler


class SafeStreamHandler(_StreamHandler):
    """windowed exe 的 stdout 可能不可用，避免输出本身刷出错误。"""

    def handleError(self, record: logging.LogRecord) -> None:
        pass

    def flush(self) -> None:
        try:
            super().flush()
        except (OSError, ValueError):
            pass


class BoundedLogQueueHandler(logging.Handler):
    """以单次 deque.append 覆盖最旧记录，不等 UI 消费。"""

    def __init__(self, maxsize: int = 1000) -> None:
        if maxsize <= 0:
            raise ValueError("日志队列容量必须为正数")
        super().__init__()
        self.queue: deque[logging.LogRecord] = deque(maxlen=maxsize)

    def handle(self, record: logging.LogRecord) -> bool:
        # 跳过 Handler 的 emit 锁；生产和消费只使用 deque 的原子操作。
        accepted = self.filter(record)
        if accepted:
            self.emit(record)
        return bool(accepted)

    def emit(self, record: logging.LogRecord) -> None:
        self.queue.append(record)

    def drain(self, limit: int = 100) -> list[logging.LogRecord]:
        out = []
        for _ in range(limit):
            try:
                out.append(self.queue.popleft())
            except IndexError:
                break
        return out


def mask_secret(s: Any, keep: int = 4) -> str:
    text = "" if s is None else str(s)
    if len(text) <= 8:
        return "****"
    if len(text) <= 24:
        return "****" + text[-2:]
    keep = max(1, keep)
    return text[:keep] + "****" + text[-keep:] if len(text) > 2 * keep else "****"


def setup_logger(cfg: dict[str, Any] | None = None) -> logging.Logger:
    section = cfg.get("logs") if cfg else None
    raw = section.get("level") if isinstance(section, dict) else None
    level = _LEVELS.get(raw.strip().lower(), logging.INFO) if isinstance(raw, str) else logging.INFO
    with _init_lock:
        return _setup_locked(level)


def _setup_locked(level: int) -> logging.Logger:
    global _initialized
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    if not _initialized:
        logger.propagate = False
        try:
            directory = logs_dir()
            if directory is not None:
                handler = DateRotatingFileHandler(directory)
                handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
                logger.addHandler(handler)
            else:
                _bootstrap_note("没有可写日志目录，文件日志已禁用")
        except (OSError, ValueError) as exc:
            _bootstrap_note("文件日志初始化失败：%s", exc)
        if sys.stdout is not None:
            console = SafeStreamHandler(sys.stdout)
            console.setFormatter(logging.Formatter("[cooppeek] %(levelname)s: %(message)s"))
            logger.addHandler(console)
        _initialized = True
    return logger


def get_logger() -> logging.Logger:
    # 已初始化后不能重设日志级别；首启与显式重配共用同一把锁。
    if _initialized:
        return logging.getLogger(LOGGER_NAME)
    with _init_lock:
        return logging.getLogger(LOGGER_NAME) if _initialized else _setup_locked(logging.INFO)


def install_excepthooks(app_name: str, on_error: Callable[[str, str], None] | None = None) -> None:
    def main_hook(kind: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        if issubclass(kind, KeyboardInterrupt):
            _original_excepthook(kind, exc, tb)
            return
        get_logger().error("主线程未捕获异常", exc_info=(kind, exc, tb))
        if on_error is not None:
            try:
                on_error(app_name, APP_ERROR_TEXT)
                return
            except Exception:
                pass
        try:
            print(APP_ERROR_TEXT)
        except Exception:
            pass

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        if not issubclass(args.exc_type, SystemExit):
            # 日志接受线程钩子提供的异常三元组，即使异常实例缺失。
            get_logger().error(
                "工作线程未捕获异常：%s",
                args.thread.name if args.thread else "未知",
                exc_info=(args.exc_type, cast(BaseException, args.exc_value), args.exc_traceback),
            )

    sys.excepthook = main_hook
    threading.excepthook = thread_hook
