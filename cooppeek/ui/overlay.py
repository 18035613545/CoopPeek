# -*- coding: utf-8 -*-
"""观看端悬浮窗：自绘零分配 VideoCanvas、convergent ui-043 限高、鼠标穿透与 HUD 状态条。"""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Callable

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QEnterEvent, QGuiApplication, QMouseEvent, QMoveEvent, QShowEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from cooppeek.core.logging import get_logger
from cooppeek.media.capture import FrameBGR
from cooppeek.ui import tokens as T
from cooppeek.ui.widgets import PillBadge, VideoCanvas, plain_label

#: 贴边余量（px）
EDGE_MARGIN = 12
#: 键盘方向微调步长（px）
NUDGE_STEP = 24
#: 画面总高上限相对屏高预留（ui-043：任务栏 + 边距）
SCREEN_H_RESERVE = 80
#: 绘制失败节流窗口（ui-012）
DRAW_FAIL_WARN_INTERVAL_S = 10.0

_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000


def _apply_win32_overlay_exstyle(hwnd: int, click_through: bool) -> None:
    """在 Windows 上同步 WS_EX_TOOLWINDOW / WS_EX_NOACTIVATE / WS_EX_TRANSPARENT。"""
    if sys.platform != "win32" or hwnd <= 0:
        return
    try:
        user32 = ctypes.windll.user32
        get_fn = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_fn = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        get_fn.restype = ctypes.c_ssize_t
        style = int(get_fn(ctypes.c_void_p(hwnd), _GWL_EXSTYLE))
        style |= _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
        if click_through:
            style |= _WS_EX_TRANSPARENT
        else:
            style &= ~_WS_EX_TRANSPARENT
        set_fn(ctypes.c_void_p(hwnd), _GWL_EXSTYLE, ctypes.c_ssize_t(style))
    except Exception:
        get_logger().debug("同步 Win32 悬浮窗扩展样式失败", exc_info=True)


class OverlayWindow(QWidget):
    """无边框置顶实时画面悬浮窗：使用复用 QImage 的 VideoCanvas 避免每帧 QPixmap 拷贝。"""

    def __init__(
        self,
        title: str = "等待画面…",
        *,
        on_toggle_panel: Callable[[], None] | None = None,
        on_next_source: Callable[[], None] | None = None,
        on_toggle_click_through: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setStyleSheet(
            f"OverlayWindow {{ background-color: {T.BG_DEEP}; border: 1px solid {T.BORDER_SUBTLE}; }}"
        )

        self._display_width = 480
        self._alpha = 0.9
        self._click_through = False
        self._user_moved = False
        self._drag_origin: QPoint | None = None
        self._drag_win_pos: QPoint | None = None

        self._draw_fails = 0
        self._draw_fail_warn_at = 0.0
        self._last_pos_size: tuple[int, int] | None = None
        self._screen_geo_valid = False
        self._cached_screen_geo: QRect | None = None
        self._cached_max_height: int | None = None
        self._cached_screen_pos: QPoint | None = None
        self._cached_layout_key: tuple[int, int, int, int, object] | None = None
        self._cached_layout_size: tuple[int, int] | None = None
        self._internal_positioning = False
        self._connected_window_handle: object | None = None
        self._last_text: str | None = None
        self._last_status_text: str | None = None
        self.has_frame = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.canvas = VideoCanvas(placeholder=title, keep_aspect=False, rounded=False, parent=self)
        self.canvas.setMinimumSize(160, 90)
        root.addWidget(self.canvas, 1)

        # 底部紧凑 HUD 状态条（1px 顶边框 + 上下各 4px 边距 + 28px 快捷按钮 = 37px，防裁剪）
        self.hud_bar = QFrame(self)
        self.hud_bar.setObjectName("overlay-hud")
        self.hud_bar.setFixedHeight(max(37, T.MIN_TARGET_SIZE + 13))
        self.hud_bar.setStyleSheet(
            f"QFrame#overlay-hud {{ background-color: {T.BG_DEEP}; border-top: 1px solid {T.DIVIDER}; "
            "border-left: none; border-right: none; border-bottom: none; }"
        )
        hud_lay = QHBoxLayout(self.hud_bar)
        hud_lay.setContentsMargins(8, 4, 8, 4)
        hud_lay.setSpacing(6)

        self.status_label = plain_label("—", self.hud_bar, role="mono")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.setStyleSheet(
            f"color: {T.FG_PRIMARY}; font-size: {T.FS_SMALL}px; border: none; background: transparent;"
        )
        hud_lay.addWidget(self.status_label, 1)

        self.codec_badge = PillBadge("—", tone="neutral", parent=self.hud_bar)
        hud_lay.addWidget(self.codec_badge)

        # 非穿透模式下悬停才浮现的快捷工具条
        self._quick_box = QWidget(self.hud_bar)
        self._quick_box.setObjectName("overlay-quick-box")
        self._quick_box.setStyleSheet(
            "QWidget#overlay-quick-box { background: transparent; border: none; }"
        )
        qb_lay = QHBoxLayout(self._quick_box)
        qb_lay.setContentsMargins(0, 0, 0, 0)
        qb_lay.setSpacing(6)
        for text, cb in (
            ("切源", on_next_source),
            ("面板", on_toggle_panel),
            ("穿透", on_toggle_click_through),
        ):
            if cb is None:
                continue
            b = QPushButton(text, self._quick_box)
            b.setProperty("variant", "overlay-quick")
            b.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(cb)
            qb_lay.addWidget(b)
        self._quick_box.setVisible(False)
        hud_lay.addWidget(self._quick_box)

        root.addWidget(self.hud_bar)

        self.set_display_width(self._display_width)
        self.set_alpha(self._alpha)

    # ------------------------- 外观参数 -------------------------

    def set_display_width(self, value: int) -> None:
        self._display_width = max(160, int(value))
        self._invalidate_geometry_cache()
        self.setMinimumWidth(self._display_width)

    def display_width(self) -> int:
        return self._display_width

    def set_alpha(self, value: float) -> None:
        self._alpha = max(0.30, min(1.0, float(value)))
        self.setWindowOpacity(self._alpha)

    def alpha(self) -> float:
        return self._alpha

    def set_click_through(self, enabled: bool) -> None:
        """切换鼠标穿透：重建 HWND 后显式恢复窗口位置，防止跳回原点。"""
        flag = bool(enabled)
        if flag == self._click_through:
            return
        self._click_through = flag
        if flag:
            self._quick_box.setVisible(False)
            self._sync_hud_compact_visibility()
        was_visible = self.isVisible()
        pos = self.pos()
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, flag)
        if was_visible:
            self.show()
            self.move(pos)
        _apply_win32_overlay_exstyle(int(self.winId()), flag)

    def click_through(self) -> bool:
        return self._click_through

    def reset_position(self) -> None:
        """清除用户拖拽锁并贴回右上角。"""
        self._user_moved = False
        self._last_pos_size = None
        self._invalidate_geometry_cache()
        self.position_top_right()

    def nudge_position(self, dx: int, dy: int) -> QPoint:
        """按方向步进微调悬浮窗位置（供无鼠标/键盘控制使用），并锁定用户位置防止新帧重置。"""
        cur = self.pos()
        nx = cur.x() + int(dx)
        ny = cur.y() + int(dy)
        geo = self._screen_geometry()
        if geo is not None:
            w = max(self.width(), self._display_width)
            h = max(self.height(), self.hud_bar.height() + 90)
            min_x = geo.left()
            max_x = max(min_x, geo.right() - w + 1)
            min_y = geo.top()
            max_y = max(min_y, geo.bottom() - h + 1)
            nx = max(min_x, min(nx, max_x))
            ny = max(min_y, min(ny, max_y))
        target = QPoint(nx, ny)
        self.move(target)
        self._user_moved = True
        self._last_pos_size = None
        self._invalidate_geometry_cache()
        return target

    # ------------------------- 多屏与限高 -------------------------

    def _invalidate_geometry_cache(self) -> None:
        self._screen_geo_valid = False
        self._cached_screen_geo = None
        self._cached_max_height = None
        self._cached_screen_pos = None
        self._cached_layout_key = None
        self._cached_layout_size = None

    def _ensure_screen_changed_hook(self) -> None:
        handle = self.windowHandle()
        if handle is None or handle is self._connected_window_handle:
            return
        try:
            handle.screenChanged.connect(self._on_screen_changed)
            self._connected_window_handle = handle
        except Exception:
            pass

    def _on_screen_changed(self, _screen: object = None) -> None:
        self._invalidate_geometry_cache()

    def _screen_geometry(self) -> QRect | None:
        screen = QGuiApplication.screenAt(self.pos()) or QGuiApplication.primaryScreen()
        return screen.availableGeometry() if screen is not None else None

    def _cached_screen_geometry(self) -> QRect | None:
        cur_pos = self.pos()
        if not self._screen_geo_valid or self._cached_screen_pos != cur_pos:
            self._cached_screen_geo = self._screen_geometry()
            self._cached_screen_pos = cur_pos
            self._screen_geo_valid = True
            self._cached_max_height = None
        return self._cached_screen_geo

    def float_max_height(self) -> int:
        cur_pos = self.pos()
        if self._cached_max_height is not None and self._cached_screen_pos == cur_pos:
            return self._cached_max_height
        geo = self._cached_screen_geometry()
        if geo is None:
            return 10000
        max_h = max(120, geo.height() - SCREEN_H_RESERVE)
        self._cached_max_height = max_h
        return max_h

    def position_top_right(self) -> None:
        geo = self._cached_screen_geometry()
        if geo is None:
            return
        w = max(self.width(), self._display_width, self.hud_bar.sizeHint().width())
        x = geo.right() - w - EDGE_MARGIN
        y = geo.top() + EDGE_MARGIN
        self._internal_positioning = True
        try:
            self.move(int(x), int(y))
        finally:
            self._internal_positioning = False
        self._cached_screen_pos = self.pos()
        self._last_pos_size = None

    def float_rect(self) -> tuple[int, int, int, int] | None:
        g = self.geometry()
        if g.width() <= 0 or g.height() <= 0:
            return None
        return g.x(), g.y(), g.width(), g.height()

    # ------------------------- 绘制与状态 -------------------------

    def show_frame(self, frame_bgr: FrameBGR) -> bool:
        """将新 BGR 帧写入复用画布，并执行 ui-043 循环收敛限高与按需重定位。"""
        try:
            h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
            if w <= 0 or h <= 0:
                return False

            hud_h = self.hud_bar.height()
            cur_pos = self.pos()
            if self._cached_screen_pos is not None and self._cached_screen_pos != cur_pos:
                self._invalidate_geometry_cache()

            layout_key = (w, h, self._display_width, hud_h, self.screen())
            if layout_key == self._cached_layout_key and self._cached_layout_size is not None:
                want_w, want_h = self._cached_layout_size
            else:
                max_canvas_h = max(90, self.float_max_height() - hud_h)
                disp_w = int(self._display_width)
                new_h = max(1, int(round(h * disp_w / float(w))))

                if new_h > max_canvas_h:
                    fit = max_canvas_h / float(new_h)
                    disp_w = max(64, int(disp_w * fit))
                    new_h = max(1, int(round(h * disp_w / float(w))))
                    while new_h > max_canvas_h and disp_w > 1:
                        disp_w = max(1, int(disp_w * 0.95))
                        new_h = max(1, int(round(h * disp_w / float(w))))

                want_w = max(64, int(disp_w))
                want_h = int(new_h) + hud_h
                self._cached_layout_key = layout_key
                self._cached_layout_size = (want_w, want_h)

            if not self.canvas.set_frame(frame_bgr):
                return False

            self.has_frame = True
            self._last_text = None
            if (want_w, want_h) != (self.width(), self.height()):
                self.setMinimumWidth(want_w)
                self.resize(want_w, want_h)

            if not self._user_moved:
                size_key = (want_w, want_h)
                if size_key != self._last_pos_size:
                    self.position_top_right()
                    self._last_pos_size = size_key
            return True
        except Exception as exc:
            self._note_draw_failure(exc)
            return False

    def _note_draw_failure(self, exc: Exception) -> None:
        now = time.monotonic()
        self._draw_fails += 1
        if self._draw_fails == 1:
            get_logger().warning("悬浮窗画面绘制失败，跳过该帧: %s", exc, exc_info=True)
            self._draw_fail_warn_at = now
        elif now - self._draw_fail_warn_at >= DRAW_FAIL_WARN_INTERVAL_S:
            get_logger().warning(
                "悬浮窗画面绘制持续失败（近 10 秒 %d 次），最近错误: %s",
                self._draw_fails - 1,
                exc,
            )
            self._draw_fail_warn_at = now
            self._draw_fails = 1

    def show_text(self, text: str) -> None:
        """清空视频帧并显示提示文字，同时作废定位缓存以便恢复画面后重新贴边。"""
        if text == self._last_text and not self.has_frame:
            return
        self._last_text = text
        self.has_frame = False
        self._last_pos_size = None
        self.canvas.set_placeholder(text)

    def update_status(self, text: str, codec: str = "—", *, warn: bool = False) -> None:
        if text != self._last_status_text:
            self._last_status_text = text
            self.status_label.setText(text)
        self.codec_badge.setText(codec or "—")
        if warn:
            self.codec_badge.set_tone("busy")
        elif codec and codec != "—":
            self.codec_badge.set_tone("online")
        else:
            self.codec_badge.set_tone("neutral")

    # ------------------------- 悬停与拖拽 -------------------------

    def _sync_hud_compact_visibility(self) -> None:
        """窄悬浮窗悬停展示快捷按钮时隐藏编码徽章，避免三个 24px+ 按钮被挤压重叠。"""
        narrow_hover = (not self._quick_box.isHidden()) and self.width() < 240
        self.codec_badge.setVisible(not narrow_hover)

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        self._sync_hud_compact_visibility()

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        if not self._internal_positioning:
            self._invalidate_geometry_cache()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._invalidate_geometry_cache()
        self._ensure_screen_changed_hook()

    def enterEvent(self, event: QEnterEvent) -> None:
        if not self._click_through:
            self._quick_box.setVisible(True)
            self._sync_hud_compact_visibility()
        super().enterEvent(event)

    def leaveEvent(self, event: object) -> None:
        self._quick_box.setVisible(False)
        self._sync_hud_compact_visibility()
        super().leaveEvent(event)  # type: ignore[arg-type]

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self._click_through and event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint()
            self._drag_win_pos = self.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            not self._click_through
            and self._drag_origin is not None
            and self._drag_win_pos is not None
        ):
            delta = event.globalPosition().toPoint() - self._drag_origin
            self.move(self._drag_win_pos + delta)
            self._user_moved = True
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._drag_origin = None
        self._drag_win_pos = None
        super().mouseReleaseEvent(event)
