# -*- coding: utf-8 -*-
"""PySide6 启动画面（替代旧 Tkinter 启动屏）：加载 assets/splash.png 或优雅矢量回退。"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from cooppeek.core.constants import APP_NAME, APP_NAME_EN, APP_VERSION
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


class _SplashBrandCard(QWidget):
    """抗锯齿矢量品牌卡片：在任意高 DPI 缩放下保持锐利，不依赖位图缩放。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(360, 144)

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = float(T.RADIUS_MD)

        # 卡片底面与细腻边框
        p.setBrush(QColor(T.BG_RAISED))
        p.setPen(QPen(QColor(T.BORDER_SUBTLE), 1.0))
        p.drawRoundedRect(rect, radius, radius)

        # 顶部强调光带
        bar_rect = QRectF(rect.left() + 18.0, rect.top() + 1.0, rect.width() - 36.0, 3.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(T.ACCENT))
        p.drawRoundedRect(bar_rect, 1.5, 1.5)

        # 左侧矢量品牌徽标（屏幕外框 + 视线光瞳）
        emblem_size = 56.0
        ex = rect.left() + 26.0
        ey = rect.center().y() - emblem_size / 2.0
        emblem_rect = QRectF(ex, ey, emblem_size, emblem_size)
        p.setBrush(QColor(T.ACCENT_MUTED))
        p.setPen(QPen(QColor(T.ACCENT_TEXT), 1.5))
        p.drawRoundedRect(emblem_rect, float(T.RADIUS_MD), float(T.RADIUS_MD))

        inner_eye = emblem_rect.adjusted(12.0, 17.0, -12.0, -17.0)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(T.FG_PRIMARY), 2.0))
        p.drawEllipse(inner_eye)

        pupil_r = 5.5
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(T.ACCENT_TEXT))
        p.drawEllipse(inner_eye.center(), pupil_r, pupil_r)

        # 右侧品牌标题、版本徽章与副标题
        text_x = emblem_rect.right() + 18.0
        text_w = max(80.0, rect.right() - text_x - 20.0)

        title_font = QFont(self.font())
        title_font.setPixelSize(T.FS_DISPLAY + 2)
        title_font.setWeight(QFont.Weight.Bold)
        p.setFont(title_font)
        p.setPen(QColor(T.FG_PRIMARY))
        title_rect = QRectF(text_x, rect.top() + 30.0, text_w, 28.0)
        p.drawText(title_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, APP_NAME)

        # 英文品牌名 + 版本胶囊
        sub_font = QFont(self.font())
        sub_font.setPixelSize(T.FS_BODY)
        sub_font.setWeight(QFont.Weight.DemiBold)
        p.setFont(sub_font)
        p.setPen(QColor(T.ACCENT_TEXT))
        ver_rect = QRectF(text_x, title_rect.bottom() + 4.0, text_w, 22.0)
        p.drawText(
            ver_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "%s  ·  v%s" % (APP_NAME_EN, APP_VERSION),
        )

        hint_font = QFont(self.font())
        hint_font.setPixelSize(T.FS_SMALL)
        hint_font.setWeight(QFont.Weight.Normal)
        p.setFont(hint_font)
        p.setPen(QColor(T.FG_SECONDARY))
        hint_rect = QRectF(text_x, ver_rect.bottom() + 6.0, text_w, 20.0)
        p.drawText(
            hint_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "低延迟队友同屏 · 硬件编码直连",
        )
        p.end()


class SplashWindow(QWidget):
    """无边框置顶启动画面：不依赖 Tkinter，首屏即可呈现抗锯齿矢量品牌与启动进度。"""

    def __init__(self, subtitle: str = "正在初始化…") -> None:
        super().__init__(None)
        self.setObjectName("splash-window")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.SplashScreen
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setAccessibleName("%s 启动画面" % APP_NAME)
        self.setFixedSize(420, 220)
        self.setStyleSheet(
            f"QWidget#splash-window {{ background-color: {T.BG_DEEP}; "
            f"border: 1px solid {T.BORDER_SUBTLE}; }}"
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 16)
        lay.setSpacing(10)

        self._brand_card = _SplashBrandCard(self)
        self._brand_card.setAccessibleName("%s 品牌标识" % APP_NAME)
        self._brand_card.setAccessibleDescription(
            "%s v%s · 低延迟队友同屏 · 硬件编码直连" % (APP_NAME_EN, APP_VERSION)
        )
        lay.addWidget(self._brand_card, 1)

        self._last_status = subtitle
        self._status = QLabel(subtitle, self)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setAccessibleName("启动进度")
        self._status.setAccessibleDescription(subtitle)
        self._status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status.setStyleSheet(
            f"color: {T.FG_SECONDARY}; font-size: {T.FS_SMALL}px; "
            "border: none; background: transparent;"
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
