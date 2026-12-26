# -*- coding: utf-8 -*-
"""GUI 崩溃弹窗与启动画面生命周期引导工具（惰性导入 PySide6，确保 --console 模式零 Qt 加载）。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from cooppeek.core.logging import get_logger

if TYPE_CHECKING:
    from cooppeek.ui.splash import SplashWindow


def notify_gui_crash(title: str, body: str) -> None:
    """在已存在 QApplication 实例时弹出强制纯文本模式的崩溃错误对话框。"""
    try:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication, QMessageBox

        if QApplication.instance() is not None:
            box = QMessageBox(None)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle(title)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText(body)
            box.setStandardButtons(QMessageBox.StandardButton.Ok)
            box.exec()
    except Exception:
        pass


@contextmanager
def splash_session(
    app_argv: list[str],
    subtitle: str,
    enabled: bool = True,
    ignore_init_error: bool = False,
) -> Iterator[SplashWindow | None]:
    """按需初始化 QApplication 与启动画面，并在发生 BaseException 时负责收尾关闭。

    正常启动路径由 ``run_host_gui`` / ``ViewerApp.run`` 在主窗口展示后关闭启动画面，
    因此仅在 ``except BaseException`` 分支调用 ``splash.finish()``。
    """
    if not enabled:
        yield None
        return

    splash: SplashWindow | None = None
    try:
        try:
            from cooppeek.ui.splash import SplashWindow
            from cooppeek.ui.viewer_app import ensure_qt_app

            ensure_qt_app(app_argv)
            splash = SplashWindow(subtitle)
            splash.show()
            splash.set_status(subtitle)
        except Exception:
            if not ignore_init_error:
                raise
            get_logger().debug("启动画面初始化失败，跳过", exc_info=True)
            splash = None

        yield splash
    except BaseException:
        if splash is not None:
            splash.finish()
        raise
