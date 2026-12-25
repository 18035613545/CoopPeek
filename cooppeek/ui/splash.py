# -*- coding: utf-8 -*-
"""PySide6 启动画面（替代旧 Tkinter 启动屏）：加载 assets/splash.png 或优雅矢量回退。"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QPixmap
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QVBoxLayout, QWidget

from cooppeek.core.constants import APP_NAME, APP_VERSION
from cooppeek.core.paths import exe_dir
from cooppeek.ui import tokens as T
from cooppeek.ui.widgets import get_announcer


def find_splash_image() -> str | None:
    """按 _MEIPASS -> exe_dir -> 仓库根顺序查找 assets/splash.png。"""
    candidates: list[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str) and meipass:
        candidates.append(os.path.join(meipass, "assets", "splash.png"))
    candidates.append(os.path.join(exe_dir(), "assets", "splash.png"))
    pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates.append(os.path.join(pkg_root, "assets", "splash.png"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


class SplashWindow(QWidget):
    """无边框置顶启动画面：不依赖 Tkinter，首屏即可呈现品牌与启动进度。"""

    def __init__(self, subtitle: str = "正在初始化…") -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.SplashScreen
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setAccessibleName("%s 启动画面" % APP_NAME)
        self.setFixedSize(420, 220)
        self.setStyleSheet(f"background-color: {T.BG_DEEP}; border: 1px solid {T.BORDER_SUBTLE};")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 20)
        lay.setSpacing(10)

        self._img_lbl: QLabel | None = None
        img_path = find_splash_image()
        pix = QPixmap(img_path) if img_path else QPixmap()
        if not pix.isNull():
            img_lbl = QLabel(self)
            img_lbl.setTextFormat(Qt.TextFormat.PlainText)
            img_lbl.setAccessibleName("%s 启动画面图像" % APP_NAME)
            img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            img_lbl.setPixmap(
                pix.scaled(
                    372,
                    136,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
            self._img_lbl = img_lbl
            lay.addWidget(img_lbl, 1)
        else:
            card = QFrame(self)
            card.setStyleSheet(
                f"background-color: {T.BG_RAISED}; border: 1px solid {T.BORDER_SUBTLE}; "
                f"border-radius: {T.RADIUS_MD}px;"
            )
            cl = QVBoxLayout(card)
            cl.setContentsMargins(20, 22, 20, 22)
            cl.setSpacing(6)
            title = QLabel(APP_NAME, card)
            title.setTextFormat(Qt.TextFormat.PlainText)
            title.setAlignment(Qt.AlignmentFlag.AlignCenter)
            title.setStyleSheet(
                f"color: {T.FG_PRIMARY}; font-size: {T.FS_DISPLAY}px; font-weight: 700; border: none;"
            )
            ver = QLabel("v%s · 低延迟队友同屏" % APP_VERSION, card)
            ver.setTextFormat(Qt.TextFormat.PlainText)
            ver.setAlignment(Qt.AlignmentFlag.AlignCenter)
            ver.setStyleSheet(
                f"color: {T.ACCENT_TEXT}; font-size: {T.FS_BODY}px; font-weight: 600; border: none;"
            )
            cl.addStretch(1)
            cl.addWidget(title)
            cl.addWidget(ver)
            cl.addStretch(1)
            lay.addWidget(card, 1)

        self._last_status = subtitle
        self._status = QLabel(subtitle, self)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setAccessibleName("启动进度")
        self._status.setAccessibleDescription(subtitle)
        self._status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status.setStyleSheet(
            f"color: {T.FG_SECONDARY}; font-size: {T.FS_SMALL}px; border: none;"
        )
        lay.addWidget(self._status)
        self._center_on_primary()

    def _center_on_primary(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.left() + (geo.width() - self.width()) // 2
        y = geo.top() + (geo.height() - self.height()) // 2
        self.move(x, y)

    def set_status(self, text: str) -> None:
        changed = text != self._last_status
        self._last_status = text
        self._status.setText(text)
        if changed:
            get_announcer().announce(self._status, text, urgency="polite")
        app = QApplication.instance()
        if app is not None:
            app.processEvents()

    def finish(self) -> None:
        self.hide()
        self.close()
