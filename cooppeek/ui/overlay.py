# -*- coding: utf-8 -*-
"""观看端悬浮窗：自绘零分配 VideoCanvas、convergent ui-043 限高、鼠标穿透与 HUD 状态条。"""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Callable

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import (
    QEnterEvent,
    QFontMetrics,
    QGuiApplication,
    QMouseEvent,
    QMoveEvent,
    QPainter,
    QPaintEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from cooppeek.core.logging import get_logger
from cooppeek.media.capture import FrameBGR
from cooppeek.ui import tokens as T
from cooppeek.ui.widgets import PillBadge, VideoCanvas, get_announcer
from cooppeek.viewer.controller import WIDTH_MAX, WIDTH_MIN, fit_display_width

#: 贴边余量（px）
EDGE_MARGIN = 12
#: 键盘方向微调步长（px）
NUDGE_STEP = 24
#: 画面总高上限相对屏高预留（ui-043：任务栏 + 边距）
SCREEN_H_RESERVE = 80
#: 绘制失败节流窗口（ui-012）
DRAW_FAIL_WARN_INTERVAL_S = 10.0
#: 左右边缘拖拽缩放命中宽度（px）
RESIZE_BORDER = 8

#: 合法四角贴靠预设
CORNER_PRESETS = ("top_left", "top_right", "bottom_left", "bottom_right")


def clamp_overlay_pos(
    pos: tuple[int, int],
    size: tuple[int, int],
    screen_rects: list[tuple[int, int, int, int]],
    primary_rect: tuple[int, int, int, int] | None,
) -> tuple[int, int] | None:
    """将保存的悬浮窗坐标钳制到可用显示器内；若原显示器已断开则回落至主屏。"""
    px, py = int(pos[0]), int(pos[1])
    w = max(1, int(size[0]))
    h = max(1, int(size[1]))

    target: tuple[int, int, int, int] | None = None
    for rx, ry, rw, rh in screen_rects:
        if rw > 0 and rh > 0 and rx <= px < rx + rw and ry <= py < ry + rh:
            target = (rx, ry, rw, rh)
            break

    if target is None:
        if primary_rect is not None and primary_rect[2] > 0 and primary_rect[3] > 0:
            target = primary_rect
        elif screen_rects:
            target = screen_rects[0]
        else:
            return None

    tx, ty, tw, th = target
    max_x = max(tx, tx + tw - w)
    max_y = max(ty, ty + th - h)
    return max(tx, min(px, max_x)), max(ty, min(py, max_y))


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


class _ElidedPlainLabel(QLabel):
    """纯文本单行标签：保持 text() 完整，同时在绘制时按可用宽度右侧省略。"""

    def __init__(self, text: str = "", parent: QWidget | None = None, *, role: str = "") -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        if role:
            self.setProperty("role", role)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        rect = self.contentsRect()
        if rect.width() > 0 and rect.height() > 0:
            fm = QFontMetrics(self.font())
            elided = fm.elidedText(self.text(), Qt.TextElideMode.ElideRight, rect.width())
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.setFont(self.font())
            painter.drawText(
                rect,
                int(self.alignment() | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine),
                elided,
            )
        painter.end()


class OverlayWindow(QWidget):
    """无边框置顶实时画面悬浮窗：使用复用 QImage 的 VideoCanvas 避免每帧 QPixmap 拷贝。"""

    def __init__(
        self,
        title: str = "等待画面…",
        *,
        on_toggle_panel: Callable[[], None] | None = None,
        on_next_source: Callable[[], None] | None = None,
        on_toggle_click_through: Callable[[], None] | None = None,
        on_position_changed: Callable[[int, int], None] | None = None,
        on_width_resized: Callable[[int], None] | None = None,
        on_toggle_visible: Callable[[], None] | None = None,
        on_toggle_mute: Callable[[], None] | None = None,
        on_open_stage: Callable[[], None] | None = None,
        on_toggle_stage_fullscreen: Callable[[], None] | None = None,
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
        self.setAccessibleName("队友画面悬浮窗")
        self.setMouseTracking(True)
        self.setStyleSheet(
            f"OverlayWindow {{ background-color: {T.BG_DEEP}; border: 1px solid {T.BORDER_SUBTLE}; }}"
        )

        self._on_position_changed = on_position_changed
        self._on_width_resized = on_width_resized
        self._on_open_stage = on_open_stage
        self._on_toggle_stage_fullscreen = on_toggle_stage_fullscreen

        self._display_width = 480
        self._alpha = 0.9
        self._click_through = False
        self._audio_muted = False
        self._mute_btn: QPushButton | None = None
        self._user_moved = False
        self._drag_origin: QPoint | None = None
        self._drag_win_pos: QPoint | None = None
        self._drag_moved = False
        self._resize_edge: str = ""
        self._resize_origin: QPoint | None = None
        self._resize_start_width = 480
        self._resize_start_right = 0
        self._resize_start_height = 0
        self._resize_start_pos: QPoint | None = None
        self._hovered = False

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

        self.canvas = VideoCanvas(
            placeholder=title,
            keep_aspect=False,
            rounded=False,
            accessible_name="悬浮窗实时画面",
            parent=self,
        )
        self.canvas.setMinimumSize(160, 90)
        self.canvas.setMouseTracking(True)
        self.canvas.double_clicked.connect(self._handle_double_click_expand)
        root.addWidget(self.canvas, 1)

        # 底部紧凑 HUD 状态条（随字体缩放自适应高度，保留最小高度防裁剪）
        self.hud_bar = QFrame(self)
        self.hud_bar.setObjectName("overlay-hud")
        self.hud_bar.setMouseTracking(True)
        min_hud_h = max(37, T.MIN_TARGET_SIZE + 13)
        self.hud_bar.setMinimumHeight(min_hud_h)
        self.hud_bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.hud_bar.setStyleSheet(
            f"QFrame#overlay-hud {{ background-color: {T.BG_DEEP}; border-top: 1px solid {T.DIVIDER}; "
            "border-left: none; border-right: none; border-bottom: none; }"
        )
        hud_lay = QHBoxLayout(self.hud_bar)
        hud_lay.setContentsMargins(8, 4, 8, 4)
        hud_lay.setSpacing(6)

        self.status_label: QLabel = _ElidedPlainLabel("—", self.hud_bar, role="mono")
        self.status_label.setAccessibleName("悬浮窗状态")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.setStyleSheet(
            f"color: {T.FG_PRIMARY}; border: none; background: transparent;"
        )
        hud_lay.addWidget(self.status_label, 1)

        self.codec_badge = PillBadge("—", tone="neutral", parent=self.hud_bar)
        hud_lay.addWidget(self.codec_badge)

        self.lock_badge = PillBadge("穿透锁定", tone="accent", parent=self.hud_bar)
        self.lock_badge.setToolTip("鼠标穿透已开启，按快捷键或通过控制面板关闭以拖拽/缩放")
        self.lock_badge.setAccessibleName("鼠标穿透已锁定")
        self.lock_badge.setVisible(self._click_through)
        hud_lay.addWidget(self.lock_badge)

        # 非穿透模式下悬停才浮现的快捷工具条
        self._quick_box = QWidget(self.hud_bar)
        self._quick_box.setObjectName("overlay-quick-box")
        self._quick_box.setStyleSheet(
            "QWidget#overlay-quick-box { background: transparent; border: none; }"
        )
        qb_lay = QHBoxLayout(self._quick_box)
        qb_lay.setContentsMargins(0, 0, 0, 0)
        qb_lay.setSpacing(6)
        if on_toggle_mute is not None:
            mute_btn = QPushButton("静音", self._quick_box)
            mute_btn.setProperty("variant", "overlay-quick")
            mute_btn.setCheckable(True)
            mute_btn.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
            mute_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            mute_btn.setAccessibleName("静音，点击静音")
            mute_btn.setToolTip("点击静音或恢复伴音")
            mute_btn.clicked.connect(on_toggle_mute)
            qb_lay.addWidget(mute_btn)
            self._mute_btn = mute_btn
        self._stage_quick_buttons: list[QPushButton] = []
        for text, acc_name, cb, is_stage_btn in (
            ("弹出", "弹出独立舞台窗口", on_open_stage, True),
            ("全屏", "全屏观看当前画面", on_toggle_stage_fullscreen, True),
            ("切源", "切源，切换下一个画面源", on_next_source, False),
            ("面板", "面板，显示或隐藏观看端控制面板", on_toggle_panel, False),
            ("穿透", "穿透，切换悬浮窗鼠标穿透", on_toggle_click_through, False),
            ("隐藏", "隐藏悬浮窗", on_toggle_visible, False),
        ):
            if cb is None:
                continue
            b = QPushButton(text, self._quick_box)
            b.setProperty("variant", "overlay-quick")
            b.setAccessibleName(acc_name)
            b.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(cb)
            qb_lay.addWidget(b)
            if is_stage_btn:
                self._stage_quick_buttons.append(b)
        self._quick_box.setVisible(False)
        hud_lay.addWidget(self._quick_box)

        # 窄悬浮窗（<240px）悬停时的紧凑溢出菜单按钮（保持 HUD 37px 单行高度并给状态文本留出空间）
        self._overflow_menu = QMenu(self)
        self._overflow_menu.setObjectName("overlay-overflow-menu")
        self._overflow_menu.setStyleSheet(
            f"QMenu#overlay-overflow-menu {{ background-color: {T.BG_RAISED}; color: {T.FG_PRIMARY}; "
            f"border: 1px solid {T.BORDER_SUBTLE}; border-radius: {T.RADIUS_SM}px; "
            f"padding: 4px 0px; }}"
            f"QMenu#overlay-overflow-menu::item {{ background-color: transparent; color: {T.FG_PRIMARY}; "
            f"padding: 6px 12px; min-height: {T.MIN_TARGET_SIZE}px; }}"
            f"QMenu#overlay-overflow-menu::item:selected {{ background-color: {T.ACCENT_MUTED}; "
            f"color: {T.ACCENT_TEXT}; }}"
        )
        for text, cb in (
            ("切源", on_next_source),
            ("面板", on_toggle_panel),
            ("穿透", on_toggle_click_through),
            ("隐藏", on_toggle_visible),
        ):
            if cb is None:
                continue
            act = self._overflow_menu.addAction(text)
            act.triggered.connect(cb)
        self._overflow_menu.aboutToHide.connect(self._on_overflow_menu_hidden)

        self._overflow_btn = QPushButton("更多", self.hud_bar)
        self._overflow_btn.setObjectName("overlay-overflow-btn")
        self._overflow_btn.setProperty("variant", "overlay-quick")
        self._overflow_btn.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
        self._overflow_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._overflow_btn.setAccessibleName("更多快捷操作")
        self._overflow_btn.setToolTip("更多快捷操作")
        self._overflow_btn.setVisible(False)
        self._overflow_btn.clicked.connect(self._open_overflow_menu)
        hud_lay.addWidget(self._overflow_btn)

        root.addWidget(self.hud_bar)
        self.status_label.ensurePolished()
        self.hud_bar.ensurePolished()
        hud_min_h = max(min_hud_h, self.hud_bar.sizeHint().height())
        self.hud_bar.setMinimumHeight(hud_min_h)
        self.hud_bar.resize(self.hud_bar.width(), hud_min_h)

        self.set_display_width(self._display_width)
        self.set_alpha(self._alpha)

    # ------------------------- 外观参数 -------------------------

    def set_display_width(self, value: int) -> None:
        self._display_width = max(WIDTH_MIN, min(WIDTH_MAX, int(value)))
        self._invalidate_geometry_cache()
        self.setMinimumWidth(self._display_width)

    def display_width(self) -> int:
        return self._display_width

    def set_alpha(self, value: float) -> None:
        self._alpha = max(0.30, min(1.0, float(value)))
        self.setWindowOpacity(self._alpha)

    def alpha(self) -> float:
        return self._alpha

    def set_audio_muted(self, muted: bool) -> None:
        """同步悬浮窗快捷工具栏的静音按钮状态。"""
        flag = bool(muted)
        self._audio_muted = flag
        if self._mute_btn is not None:
            self._mute_btn.blockSignals(True)
            self._mute_btn.setChecked(flag)
            self._mute_btn.setText("已静音" if flag else "静音")
            self._mute_btn.setToolTip("点击恢复伴音" if flag else "点击静音")
            acc_name = "已静音，点击恢复伴音" if flag else "静音，点击静音"
            name_changed = self._mute_btn.accessibleName() != acc_name
            self._mute_btn.setAccessibleName(acc_name)
            self._mute_btn.blockSignals(False)
            if name_changed:
                get_announcer().notify_name_changed(self._mute_btn)

    def audio_muted(self) -> bool:
        return self._audio_muted

    def set_click_through(self, enabled: bool) -> None:
        """切换鼠标穿透：重建 HWND 后显式恢复窗口位置，防止跳回原点。"""
        flag = bool(enabled)
        if flag == self._click_through:
            self.lock_badge.setVisible(flag)
            return
        self._click_through = flag
        self.lock_badge.setVisible(flag)
        if flag:
            self._hovered = False
            self._quick_box.setVisible(False)
            self._overflow_btn.setVisible(False)
            self._overflow_menu.hide()
            self._drag_origin = None
            self._drag_win_pos = None
            self._drag_moved = False
            self._resize_edge = ""
            self._resize_origin = None
            self._resize_start_pos = None
            self.unsetCursor()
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

    def _emit_position_changed(self, x: int, y: int) -> None:
        if self._on_position_changed is not None:
            try:
                self._on_position_changed(int(x), int(y))
            except Exception:
                get_logger().debug("悬浮窗位置变更回调异常", exc_info=True)

    def _emit_width_resized(self, width: int) -> None:
        if self._on_width_resized is not None:
            try:
                self._on_width_resized(int(width))
            except Exception:
                get_logger().debug("悬浮窗宽度变更回调异常", exc_info=True)

    def reset_position(self) -> None:
        """清除用户拖拽锁并贴回右上角。"""
        self._user_moved = False
        self._last_pos_size = None
        self._invalidate_geometry_cache()
        self.position_top_right()

    def position_corner(self, corner: str) -> QPoint | None:
        """将悬浮窗快速贴靠到屏幕四角之一（top_left / top_right / bottom_left / bottom_right）。"""
        if corner not in CORNER_PRESETS:
            return None
        geo = self._cached_screen_geometry()
        if geo is None:
            return None
        w = max(self.width(), self._display_width, self.hud_bar.sizeHint().width())
        h = max(self.height(), self.hud_bar.height() + 90)
        if corner in ("top_left", "bottom_left"):
            x = geo.left() + EDGE_MARGIN
        else:
            x = geo.right() - w - EDGE_MARGIN
        if corner in ("top_left", "top_right"):
            y = geo.top() + EDGE_MARGIN
        else:
            y = geo.bottom() - h - EDGE_MARGIN
        min_x = geo.left()
        max_x = max(min_x, geo.right() - w + 1)
        min_y = geo.top()
        max_y = max(min_y, geo.bottom() - h + 1)
        target = QPoint(max(min_x, min(int(x), max_x)), max(min_y, min(int(y), max_y)))
        self._internal_positioning = True
        try:
            self.move(target)
        finally:
            self._internal_positioning = False
        self._user_moved = True
        self._cached_screen_pos = self.pos()
        self._last_pos_size = None
        self._emit_position_changed(target.x(), target.y())
        return target

    def restore_position(self, x: int, y: int) -> QPoint | None:
        """按已保存坐标恢复悬浮窗位置，并钳制到当前可用显示器范围内；无可用屏时回退右上角。"""
        screens = QGuiApplication.screens()
        screen_rects = [
            (g.left(), g.top(), g.width(), g.height())
            for s in screens
            if (g := s.availableGeometry()).width() > 0 and g.height() > 0
        ]
        primary = QGuiApplication.primaryScreen()
        primary_rect: tuple[int, int, int, int] | None = None
        if primary is not None:
            pg = primary.availableGeometry()
            if pg.width() > 0 and pg.height() > 0:
                primary_rect = (pg.left(), pg.top(), pg.width(), pg.height())

        w = max(self.width(), self._display_width, self.hud_bar.sizeHint().width())
        h = max(self.height(), self.hud_bar.height() + 90)
        clamped = clamp_overlay_pos((int(x), int(y)), (w, h), screen_rects, primary_rect)
        if clamped is None:
            self.position_top_right()
            return None
        target = QPoint(clamped[0], clamped[1])
        self._internal_positioning = True
        try:
            self.move(target)
        finally:
            self._internal_positioning = False
        self._user_moved = True
        self._last_pos_size = None
        self._invalidate_geometry_cache()
        return target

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
        self._emit_position_changed(target.x(), target.y())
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

    def active_screen_width(self) -> int | None:
        """返回悬浮窗当前所在显示器的可用宽度；无可用屏时返回 None。"""
        geo = self._screen_geometry()
        return geo.width() if geo is not None and geo.width() > 0 else None

    def _clamp_to_active_screen(
        self,
        *,
        width: int | None = None,
        height: int | None = None,
        geo: QRect | None = None,
        emit_if_moved: bool = False,
    ) -> bool:
        """将悬浮窗坐标钳制到当前所在显示器的 availableGeometry() 内，返回是否发生位移。"""
        target_geo = geo if geo is not None else self._cached_screen_geometry()
        if target_geo is None:
            return False
        w = max(1, int(self.width() if width is None else width))
        h = max(1, int(self.height() if height is None else height))
        cur = self.pos()
        min_x = target_geo.left()
        max_x = max(min_x, target_geo.right() - w + 1)
        min_y = target_geo.top()
        max_y = max(min_y, target_geo.bottom() - h + 1)
        nx = max(min_x, min(cur.x(), max_x))
        ny = max(min_y, min(cur.y(), max_y))
        if nx == cur.x() and ny == cur.y():
            return False
        self._internal_positioning = True
        try:
            self.move(nx, ny)
        finally:
            self._internal_positioning = False
        self._cached_screen_pos = self.pos()
        if emit_if_moved:
            self._emit_position_changed(nx, ny)
        return True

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

            hud_h = max(
                self.hud_bar.height(),
                self.hud_bar.sizeHint().height(),
                self.hud_bar.minimumHeight(),
            )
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
            resized = (want_w, want_h) != (self.width(), self.height())
            if resized:
                self.setMinimumWidth(want_w)
                self.resize(want_w, want_h)

            if not self._user_moved:
                size_key = (want_w, want_h)
                if size_key != self._last_pos_size:
                    self.position_top_right()
                    self._last_pos_size = size_key
            elif resized:
                self._clamp_to_active_screen(width=want_w, height=want_h, emit_if_moved=True)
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
        get_announcer().announce(self, text, urgency="polite")

    def update_status(
        self,
        text: str,
        codec: str = "—",
        *,
        warn: bool = False,
        announce: bool = True,
    ) -> None:
        if text != self._last_status_text:
            self._last_status_text = text
            self.status_label.setText(text)
            self.status_label.setAccessibleDescription(text)
            if announce:
                get_announcer().announce(self.status_label, text, urgency="polite")
        self.codec_badge.setText(codec or "—")
        if warn:
            self.codec_badge.set_tone("busy")
        elif codec and codec != "—":
            self.codec_badge.set_tone("online")
        else:
            self.codec_badge.set_tone("neutral")

    # ------------------------- 悬停与拖拽 -------------------------

    def _open_overflow_menu(self) -> None:
        if self._click_through or not self._overflow_menu.actions():
            return
        hint = self._overflow_menu.sizeHint()
        btn_top_right = self._overflow_btn.mapToGlobal(QPoint(self._overflow_btn.width(), 0))
        popup_x = btn_top_right.x() - hint.width()
        popup_y = btn_top_right.y() - hint.height() - 4
        geo = self._cached_screen_geometry()
        if geo is not None:
            popup_x = max(geo.left(), min(popup_x, geo.right() - hint.width() + 1))
            if popup_y < geo.top():
                popup_y = (
                    self._overflow_btn.mapToGlobal(QPoint(0, self._overflow_btn.height())).y() + 4
                )
            popup_y = max(geo.top(), min(popup_y, geo.bottom() - hint.height() + 1))
        self._overflow_menu.popup(QPoint(popup_x, popup_y))

    def _on_overflow_menu_hidden(self) -> None:
        if not self.underMouse():
            self._hovered = False
            self._quick_box.setVisible(False)
            self._overflow_btn.setVisible(False)
            self._sync_hud_compact_visibility()

    def _sync_hud_compact_visibility(self) -> None:
        """窄悬浮窗悬停时折叠快捷按钮为「更多」溢出菜单并隐藏编码徽章，避免挤压状态文本。"""
        hovering = (not self._click_through) and (
            self._hovered
            or not self._quick_box.isHidden()
            or not self._overflow_btn.isHidden()
            or self._overflow_menu.isVisible()
        )
        if not hovering:
            self._quick_box.setVisible(False)
            self._overflow_btn.setVisible(False)
            self.codec_badge.setVisible(True)
            return

        narrow = self.width() < 240
        has_overflow = bool(self._overflow_menu.actions())
        if narrow:
            self._quick_box.setVisible(False)
            self._overflow_btn.setVisible(has_overflow)
            self.codec_badge.setVisible(not has_overflow)
            for btn in self._stage_quick_buttons:
                btn.setVisible(False)
            return

        self._overflow_btn.setVisible(False)
        if self._overflow_menu.isVisible():
            self._overflow_menu.hide()
        self._quick_box.setVisible(True)
        self.codec_badge.setVisible(True)
        hide_stage_btns = self.width() < 280
        for btn in self._stage_quick_buttons:
            btn.setVisible(not hide_stage_btns)

    def _handle_double_click_expand(self) -> None:
        if self._click_through:
            return
        self._drag_origin = None
        self._drag_win_pos = None
        self._drag_moved = False
        cb = self._on_toggle_stage_fullscreen or self._on_open_stage
        if cb is not None:
            cb()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if not self._click_through and event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if child is None or (
                child is not self._quick_box
                and not self._quick_box.isAncestorOf(child)
                and child is not self._overflow_btn
            ):
                self._handle_double_click_expand()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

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
            self._hovered = True
            self._sync_hud_compact_visibility()
        super().enterEvent(event)

    def _hit_test_resize_edge(self, local_pos: QPoint) -> str:
        if self._click_through:
            return ""
        x = local_pos.x()
        if x <= RESIZE_BORDER:
            return "left"
        if x >= max(0, self.width() - RESIZE_BORDER):
            return "right"
        return ""

    def _apply_edge_resize(self, new_width: int, edge: str) -> None:
        geo = self._cached_screen_geometry()
        screen_w = geo.width() if geo is not None else None
        clamped_w = fit_display_width(screen_w, new_width)
        hud_h = self.hud_bar.height()
        img = self.canvas.current_image()
        if img is not None and img.width() > 0 and img.height() > 0:
            canvas_h = max(90, int(round(img.height() * clamped_w / float(img.width()))))
        else:
            prev_w = max(1, self._resize_start_width)
            prev_ch = max(90, self._resize_start_height - hud_h)
            canvas_h = max(90, int(round(prev_ch * clamped_w / float(prev_w))))
        max_h = self.float_max_height()
        target_h = min(max_h, canvas_h + hud_h)

        self.set_display_width(clamped_w)
        self.resize(clamped_w, target_h)
        if edge == "left":
            new_x = self._resize_start_right - self.width()
            self._internal_positioning = True
            try:
                self.move(int(new_x), self.y())
            finally:
                self._internal_positioning = False
            self._user_moved = True
        if self._clamp_to_active_screen(
            width=clamped_w,
            height=target_h,
            geo=geo,
            emit_if_moved=False,
        ):
            self._user_moved = True

    def leaveEvent(self, event: object) -> None:
        if self._overflow_menu.isVisible():
            super().leaveEvent(event)  # type: ignore[arg-type]
            return
        self._hovered = False
        self._quick_box.setVisible(False)
        self._overflow_btn.setVisible(False)
        self._sync_hud_compact_visibility()
        if not self._resize_edge:
            self.unsetCursor()
        super().leaveEvent(event)  # type: ignore[arg-type]

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self._click_through and event.button() == Qt.MouseButton.LeftButton:
            edge = self._hit_test_resize_edge(event.position().toPoint())
            if edge:
                self._resize_edge = edge
                self._resize_origin = event.globalPosition().toPoint()
                self._resize_start_width = self._display_width
                self._resize_start_right = self.x() + self.width()
                self._resize_start_height = max(self.height(), self.hud_bar.height() + 90)
                self._resize_start_pos = self.pos()
                self._drag_origin = None
                self._drag_win_pos = None
                self._drag_moved = False
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self._resize_edge = ""
                self._resize_origin = None
                self._drag_origin = event.globalPosition().toPoint()
                self._drag_win_pos = self.pos()
                self._drag_moved = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._click_through and self._resize_edge and self._resize_origin is not None:
            dx = event.globalPosition().toPoint().x() - self._resize_origin.x()
            if self._resize_edge == "right":
                want_w = self._resize_start_width + dx
            else:
                want_w = self._resize_start_width - dx
            self._apply_edge_resize(want_w, self._resize_edge)
        elif (
            not self._click_through
            and self._drag_origin is not None
            and self._drag_win_pos is not None
        ):
            delta = event.globalPosition().toPoint() - self._drag_origin
            self.move(self._drag_win_pos + delta)
            self._user_moved = True
            self._drag_moved = True
        elif not self._click_through:
            if self._hit_test_resize_edge(event.position().toPoint()):
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self.unsetCursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        was_resizing = bool(self._resize_edge)
        resize_edge = self._resize_edge
        resize_start_pos = self._resize_start_pos
        was_dragged = self._drag_moved
        self._resize_edge = ""
        self._resize_origin = None
        self._resize_start_pos = None
        self._drag_origin = None
        self._drag_win_pos = None
        self._drag_moved = False
        if not self._click_through and not self._hit_test_resize_edge(event.position().toPoint()):
            self.unsetCursor()
        if was_resizing:
            self._emit_width_resized(self._display_width)
            if resize_edge == "left" or (
                resize_start_pos is not None and self.pos() != resize_start_pos
            ):
                self._emit_position_changed(self.x(), self.y())
        elif was_dragged:
            self._emit_position_changed(self.x(), self.y())
        super().mouseReleaseEvent(event)
