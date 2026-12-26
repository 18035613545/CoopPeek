# -*- coding: utf-8 -*-
"""PySide6 启动画面（替代旧 Tkinter 启动屏）：加载 assets/splash.png 或优雅矢量回退。"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from cooppeek.core.constants import APP_NAME, APP_NAME_EN, APP_VERSION
from cooppeek.core.paths import find_bundled_asset
from cooppeek.ui import tokens as T
from cooppeek.ui.widgets import get_announcer


def find_splash_image() -> str | None:
    """按 _MEIPASS -> exe_dir -> 仓库根顺序查找 assets/splash.png。"""
    return find_bundled_asset("splash.png")


class _SplashBrandCard(QWidget):
    """抗锯齿矢量品牌卡片：在任意高 DPI 与系统文本缩放下保持锐利且无裁剪。"""

    _HINT_TEXT = "低延迟队友同屏 · 硬件编码直连"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(360, 144)

    def _brand_fonts(self) -> tuple[QFont, QFont, QFont]:
        base_pt = self.font().pointSizeF()
        if base_pt <= 0.0:
            base_pt = T.FS_BODY_PT
        scale = base_pt / T.FS_BODY_PT

        title_font = QFont(self.font())
        title_font.setPointSizeF((T.FS_DISPLAY_PT + 1.5) * scale)
        title_font.setWeight(QFont.Weight.Bold)

        sub_font = QFont(self.font())
        sub_font.setPointSizeF(T.FS_BODY_PT * scale)
        sub_font.setWeight(QFont.Weight.DemiBold)

        hint_font = QFont(self.font())
        hint_font.setPointSizeF(T.FS_SMALL_PT * scale)
        hint_font.setWeight(QFont.Weight.Normal)
        return title_font, sub_font, hint_font

    def sizeHint(self) -> QSize:
        title_font, sub_font, hint_font = self._brand_fonts()
        fm_title = QFontMetricsF(title_font)
        fm_sub = QFontMetricsF(sub_font)
        fm_hint = QFontMetricsF(hint_font)
        ver_text = "%s  ·  v%s" % (APP_NAME_EN, APP_VERSION)
        text_w = max(
            fm_title.horizontalAdvance(APP_NAME),
            fm_sub.horizontalAdvance(ver_text),
            fm_hint.horizontalAdvance(self._HINT_TEXT),
        )
        text_h = fm_title.height() + 4.0 + fm_sub.height() + 6.0 + fm_hint.height()
        # 左侧徽标(26 + 56 + 18) + 文本宽 + 右侧边距(24)
        w = max(360, int(100.0 + text_w + 24.0))
        h = max(144, int(text_h + 48.0))
        return QSize(w, h)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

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

        # 右侧品牌标题、版本徽章与副标题（按实际字体度量垂直居中排布）
        text_x = emblem_rect.right() + 18.0
        text_w = max(80.0, rect.right() - text_x - 20.0)

        title_font, sub_font, hint_font = self._brand_fonts()
        title_h = max(28.0, QFontMetricsF(title_font).height() + 2.0)
        ver_h = max(22.0, QFontMetricsF(sub_font).height() + 2.0)
        hint_h = max(20.0, QFontMetricsF(hint_font).height() + 2.0)
        total_h = title_h + 4.0 + ver_h + 6.0 + hint_h
        top_y = max(rect.top() + 14.0, rect.center().y() - total_h / 2.0)

        p.setFont(title_font)
        p.setPen(QColor(T.FG_PRIMARY))
        title_rect = QRectF(text_x, top_y, text_w, title_h)
        p.drawText(title_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, APP_NAME)

        # 英文品牌名 + 版本胶囊
        p.setFont(sub_font)
        p.setPen(QColor(T.ACCENT_TEXT))
        ver_rect = QRectF(text_x, title_rect.bottom() + 4.0, text_w, ver_h)
        p.drawText(
            ver_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "%s  ·  v%s" % (APP_NAME_EN, APP_VERSION),
        )

        p.setFont(hint_font)
        p.setPen(QColor(T.FG_SECONDARY))
        hint_rect = QRectF(text_x, ver_rect.bottom() + 6.0, text_w, hint_h)
        p.drawText(
            hint_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self._HINT_TEXT,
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
        self.setMinimumSize(420, 220)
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
        self._status.setProperty("role", "muted")
        self._status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._status)
        self.adjustSize()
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
