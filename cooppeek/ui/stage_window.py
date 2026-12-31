# -*- coding: utf-8 -*-
"""独立可缩放与全屏舞台窗口：复用 VideoCanvas 零拷贝渲染、自动隐藏悬停 HUD 与多屏几何恢复。"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QCursor,
    QEnterEvent,
    QFocusEvent,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QMoveEvent,
    QPainter,
    QPaintEvent,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from cooppeek.core.constants import APP_NAME
from cooppeek.media.capture import FrameBGR
from cooppeek.ui import tokens as T
from cooppeek.ui.widgets import PillBadge, VideoCanvas, get_announcer, paint_focus_ring, plain_label

#: 独立舞台窗口最小宽高（px）
STAGE_MIN_W = 320
STAGE_MIN_H = 200
#: 独立舞台窗口默认宽高（px）
STAGE_DEFAULT_W = 960
STAGE_DEFAULT_H = 540
#: 悬停 HUD 条自动隐藏空闲时长（ms）
HUD_IDLE_HIDE_MS = 2500
#: 悬停 HUD 条距窗口底边与左右边距（px）
HUD_MARGIN_X = 16
HUD_MARGIN_BOTTOM = 16


def clamp_stage_geometry(
    geom: tuple[int, int, int, int],
    screen_rects: list[tuple[int, int, int, int]],
    primary_rect: tuple[int, int, int, int] | None,
    *,
    min_w: int = STAGE_MIN_W,
    min_h: int = STAGE_MIN_H,
) -> tuple[int, int, int, int] | None:
    """将保存的独立舞台窗口几何 (x, y, w, h) 钳制到可用显示器内；原屏断开时回落至主屏。

    与 `clamp_overlay_pos()` 遵循同一多屏守卫策略，但不设 960px 宽度上限，支持 1080p/1440p/4K 自由缩放。
    """
    gx, gy, gw, gh = int(geom[0]), int(geom[1]), int(geom[2]), int(geom[3])
    w = max(int(min_w), gw)
    h = max(int(min_h), gh)

    target: tuple[int, int, int, int] | None = None
    # 优先匹配左上角所在屏；若左上角略出界则按窗口中心点匹配
    cx = gx + w // 2
    cy = gy + h // 2
    for rx, ry, rw, rh in screen_rects:
        if rw > 0 and rh > 0 and rx <= gx < rx + rw and ry <= gy < ry + rh:
            target = (rx, ry, rw, rh)
            break
    if target is None:
        for rx, ry, rw, rh in screen_rects:
            if rw > 0 and rh > 0 and rx <= cx < rx + rw and ry <= cy < ry + rh:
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
    clamped_w = min(w, max(min(int(min_w), tw), tw))
    clamped_h = min(h, max(min(int(min_h), th), th))
    max_x = max(tx, tx + tw - clamped_w)
    max_y = max(ty, ty + th - clamped_h)
    clamped_x = max(tx, min(gx, max_x))
    clamped_y = max(ty, min(gy, max_y))
    return clamped_x, clamped_y, clamped_w, clamped_h


class _StageFocusRing(QWidget):
    """独立舞台窗口外缘高对比度键盘焦点环叠层（仅在窗口持焦且 HUD 隐藏时显示）。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setVisible(False)

    def paintEvent(self, _event: QPaintEvent) -> None:
        inset = T.FOCUS_RING_WIDTH + 1
        if self.width() <= inset * 2 or self.height() <= inset * 2:
            return
        painter = QPainter(self)
        ring_base = self.rect().adjusted(inset, inset, -inset, -inset)
        paint_focus_ring(
            painter,
            ring_base,
            radius=2.0,
            color=T.FOCUS_RING_COLOR,
            width=T.FOCUS_RING_WIDTH,
            offset=0,
            inner_color=T.BG_DEEP,
        )


class StageWindow(QWidget):
    """独立可缩放与原生全屏舞台窗口：标准 OS 窗口边框、保持纵横比画布与自动隐藏悬停 HUD。"""

    sig_next_source = Signal()
    sig_fullscreen_changed = Signal(bool)
    sig_geometry_changed = Signal(int, int, int, int)
    sig_closed = Signal()

    def __init__(
        self,
        title: str = "等待画面…",
        *,
        on_next_source: Callable[[], None] | None = None,
        on_fullscreen_changed: Callable[[bool], None] | None = None,
        on_geometry_changed: Callable[[int, int, int, int], None] | None = None,
        on_closed: Callable[[], None] | None = None,
        hud_idle_ms: int = HUD_IDLE_HIDE_MS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Window)
        self.setWindowTitle("%s · 独立舞台" % APP_NAME)
        self.setMinimumSize(STAGE_MIN_W, STAGE_MIN_H)
        self.resize(STAGE_DEFAULT_W, STAGE_DEFAULT_H)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setStyleSheet(f"StageWindow {{ background-color: {T.BG_DEEP}; }}")

        self._on_next_source = on_next_source
        self._on_fullscreen_changed = on_fullscreen_changed
        self._on_geometry_changed = on_geometry_changed
        self._on_closed = on_closed

        self._topmost = False
        self._force_close = False
        self._was_maximized_before_fullscreen = False
        self._is_fullscreen_state = False
        self._restoring_geometry = False
        self._recreating_window = False
        self._ignore_hover_cursor_pos: QPoint | None = None
        self._windowed_geometry: tuple[int, int, int, int] | None = None
        self._last_text: str | None = None
        self._last_status_text: str | None = None
        self.has_frame = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.canvas = VideoCanvas(placeholder=title, keep_aspect=True, rounded=False, parent=self)
        self.canvas.setMouseTracking(True)
        self.canvas.double_clicked.connect(self.toggle_fullscreen)
        self.canvas.installEventFilter(self)
        root.addWidget(self.canvas, 1)

        # 键盘焦点环叠层：位于画布之上、HUD 之下，避免全出血画布遮挡窗口级焦点指示器
        self._focus_ring = _StageFocusRing(self)

        # 悬浮于视频画布底部的自动隐藏 HUD 控制条
        self.hud_bar = QFrame(self)
        self.hud_bar.setObjectName("stage-hud")
        self.hud_bar.setMouseTracking(True)
        self.hud_bar.setFixedHeight(max(44, T.MIN_TARGET_SIZE + 18))
        self.hud_bar.setStyleSheet(
            "QFrame#stage-hud {"
            " background-color: rgba(18, 20, 26, 224);"
            f" border: 1px solid {T.BORDER_SUBTLE};"
            f" border-radius: {T.RADIUS_MD}px;"
            " }"
        )
        self.hud_bar.installEventFilter(self)

        hud_lay = QHBoxLayout(self.hud_bar)
        hud_lay.setContentsMargins(12, 6, 12, 6)
        hud_lay.setSpacing(8)

        self.status_label = plain_label("—", self.hud_bar, role="mono")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.setStyleSheet(
            f"color: {T.FG_PRIMARY}; font-size: {T.FS_SMALL}px; border: none; background: transparent;"
        )
        hud_lay.addWidget(self.status_label, 1)

        self.codec_badge = PillBadge("—", tone="neutral", parent=self.hud_bar)
        hud_lay.addWidget(self.codec_badge)

        self.btn_next_source = QPushButton("切源", self.hud_bar)
        self.btn_next_source.setProperty("variant", "overlay-quick")
        self.btn_next_source.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
        self.btn_next_source.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_next_source.setToolTip("切换到下一个队友画面源")
        self.btn_next_source.setAccessibleName("切源：切换下一个画面源")
        self.btn_next_source.clicked.connect(self._handle_next_source)
        hud_lay.addWidget(self.btn_next_source)

        self.btn_topmost = QPushButton("置顶", self.hud_bar)
        self.btn_topmost.setProperty("variant", "overlay-quick")
        self.btn_topmost.setCheckable(True)
        self.btn_topmost.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
        self.btn_topmost.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_topmost.setToolTip("切换独立舞台窗口始终置顶（快捷键 T）")
        self.btn_topmost.setAccessibleName("独立舞台始终置顶")
        self.btn_topmost.toggled.connect(self.set_topmost)
        hud_lay.addWidget(self.btn_topmost)

        self.btn_fullscreen = QPushButton("全屏", self.hud_bar)
        self.btn_fullscreen.setProperty("variant", "overlay-quick")
        self.btn_fullscreen.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
        self.btn_fullscreen.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_fullscreen.setToolTip("切换原生全屏（双击画面或按 F11 / Esc）")
        self.btn_fullscreen.setAccessibleName("全屏")
        self.btn_fullscreen.clicked.connect(self.toggle_fullscreen)
        hud_lay.addWidget(self.btn_fullscreen)

        self.btn_close = QPushButton("关闭", self.hud_bar)
        self.btn_close.setProperty("variant", "overlay-quick")
        self.btn_close.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setToolTip("关闭独立舞台窗口（不断开频道连接）")
        self.btn_close.setAccessibleName("关闭独立舞台窗口")
        self.btn_close.clicked.connect(self.close)
        hud_lay.addWidget(self.btn_close)

        self._hud_buttons: tuple[QPushButton, ...] = (
            self.btn_next_source,
            self.btn_topmost,
            self.btn_fullscreen,
            self.btn_close,
        )
        for btn in self._hud_buttons:
            btn.installEventFilter(self)
        QWidget.setTabOrder(self, self.btn_next_source)
        QWidget.setTabOrder(self.btn_next_source, self.btn_topmost)
        QWidget.setTabOrder(self.btn_topmost, self.btn_fullscreen)
        QWidget.setTabOrder(self.btn_fullscreen, self.btn_close)

        self.hud_bar.setVisible(False)

        self._hud_hide_timer = QTimer(self)
        self._hud_hide_timer.setSingleShot(True)
        self._hud_hide_timer.setInterval(max(100, int(hud_idle_ms)))
        self._hud_hide_timer.timeout.connect(self._on_hud_hide_timeout)

        self._position_hud_bar()

    # ------------------------- 绘制与状态 -------------------------

    def set_image(self, image: QImage | None, placeholder: str = "") -> bool:
        """零拷贝共享已有 QImage 引用；无图像时显示占位文字。"""
        if image is not None and not image.isNull():
            ok = self.canvas.set_image(image)
            if ok:
                self.has_frame = True
                self._last_text = None
            return ok
        self.show_text(placeholder)
        return False

    def show_frame(self, frame_bgr: FrameBGR) -> bool:
        """兜底路径：当悬浮窗未解码帧时直接写入 BGR 帧。"""
        if self.canvas.set_frame(frame_bgr):
            self.has_frame = True
            self._last_text = None
            return True
        return False

    def show_text(self, text: str) -> None:
        """清空视频帧并显示居中提示文字。"""
        if text == self._last_text and not self.has_frame:
            return
        self._last_text = text
        self.has_frame = False
        self.canvas.set_placeholder(text)
        get_announcer().announce(self, text, urgency="polite")

    def update_status(self, text: str, codec: str = "—", *, warn: bool = False) -> None:
        if text != self._last_status_text:
            self._last_status_text = text
            self.status_label.setText(text)
            self.setWindowTitle("%s · %s" % (APP_NAME, text) if text and text != "—" else APP_NAME)
            get_announcer().announce(self.status_label, text, urgency="polite")
        self.codec_badge.setText(codec or "—")
        if warn:
            self.codec_badge.set_tone("busy")
        elif codec and codec != "—":
            self.codec_badge.set_tone("online")
        else:
            self.codec_badge.set_tone("neutral")

    # ------------------------- 置顶、全屏与几何 -------------------------

    def _current_stage_focus_widget(self) -> QWidget | None:
        fw = QApplication.focusWidget()
        if fw is not None and (fw is self or self.isAncestorOf(fw)):
            return fw
        if self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            local_fw = self.focusWidget()
            if local_fw is not None and (local_fw is self or self.isAncestorOf(local_fw)):
                return local_fw
        return None

    def _restore_focus_widget(self, target: QWidget | None) -> None:
        if target is None:
            return
        try:
            if not self.isVisible() or not target.isVisible():
                return
            self.activateWindow()
            target.setFocus(Qt.FocusReason.OtherFocusReason)
            self._sync_focus_ring()
        except RuntimeError:
            pass

    def is_topmost(self) -> bool:
        return self._topmost

    def set_topmost(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag == self._topmost:
            if self.btn_topmost.isChecked() != flag:
                self.btn_topmost.blockSignals(True)
                self.btn_topmost.setChecked(flag)
                self.btn_topmost.blockSignals(False)
            return
        prior_focus = self._current_stage_focus_widget()
        self._topmost = flag
        if self.btn_topmost.isChecked() != flag:
            self.btn_topmost.blockSignals(True)
            self.btn_topmost.setChecked(flag)
            self.btn_topmost.blockSignals(False)
        was_visible = self.isVisible()
        was_hud_visible = self.hud_bar.isVisible()
        was_fullscreen = self.is_fullscreen()
        was_maximized = self.isMaximized()
        geo = self.geometry()
        if was_visible and not was_hud_visible:
            self._ignore_hover_cursor_pos = QCursor.pos()
        self._recreating_window = True
        try:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, flag)
            if was_visible:
                if was_fullscreen:
                    self.showFullScreen()
                elif was_maximized:
                    self.showMaximized()
                else:
                    self.setGeometry(geo)
                    self.show()
                    if self.geometry() != geo:
                        self.setGeometry(geo)
                self.raise_()
                if prior_focus is not None:
                    self._restore_focus_widget(prior_focus)
                    QTimer.singleShot(0, lambda t=prior_focus: self._restore_focus_widget(t))
        finally:
            self._recreating_window = False
        get_announcer().announce(
            self.btn_topmost,
            "已开启独立舞台始终置顶" if flag else "已取消独立舞台始终置顶",
            urgency="polite",
        )

    def is_fullscreen(self) -> bool:
        return self._is_fullscreen_state or self.isFullScreen()

    def _capture_windowed_geometry(self) -> tuple[int, int, int, int] | None:
        if (
            not self.isVisible()
            or self.isFullScreen()
            or self._is_fullscreen_state
            or self.isMaximized()
        ):
            return self._windowed_geometry
        g = self.geometry()
        if g.width() >= STAGE_MIN_W and g.height() >= STAGE_MIN_H:
            self._windowed_geometry = (g.x(), g.y(), g.width(), g.height())
        return self._windowed_geometry

    def windowed_geometry(self) -> tuple[int, int, int, int] | None:
        """返回最近一次有效的非全屏窗口几何 (x, y, w, h)。"""
        return self._capture_windowed_geometry()

    def restore_geometry_clamped(
        self, geom: tuple[int, int, int, int]
    ) -> tuple[int, int, int, int] | None:
        """按已保存几何恢复窗口大小与位置，并钳制到当前已连接显示器范围内。"""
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

        clamped = clamp_stage_geometry(geom, screen_rects, primary_rect)
        if clamped is None:
            return None
        self._restoring_geometry = True
        try:
            self.setGeometry(QRect(clamped[0], clamped[1], clamped[2], clamped[3]))
        finally:
            self._restoring_geometry = False
        self._windowed_geometry = clamped
        return clamped

    def _sync_fullscreen_button(self, is_fullscreen: bool) -> None:
        text = "退出全屏" if is_fullscreen else "全屏"
        if self.btn_fullscreen.text() != text:
            self.btn_fullscreen.setText(text)
        if self.btn_fullscreen.accessibleName() != text:
            self.btn_fullscreen.setAccessibleName(text)
            get_announcer().notify_name_changed(self.btn_fullscreen)

    def enter_fullscreen(self) -> None:
        if self.is_fullscreen() and self.isVisible():
            self.raise_()
            self.activateWindow()
            return
        self._was_maximized_before_fullscreen = self.isMaximized()
        if not self._was_maximized_before_fullscreen and not self.isFullScreen():
            self._capture_windowed_geometry()
        self._is_fullscreen_state = True
        self._sync_fullscreen_button(True)
        self.showFullScreen()
        self.raise_()
        self.activateWindow()
        self._position_hud_bar()
        self._emit_fullscreen_changed(True)
        get_announcer().announce(self, "已进入独立舞台全屏模式", urgency="polite")

    def exit_fullscreen(self) -> None:
        if not self.is_fullscreen():
            return
        self._is_fullscreen_state = False
        self._sync_fullscreen_button(False)
        if self._was_maximized_before_fullscreen:
            self.showMaximized()
        else:
            self.showNormal()
            if self._windowed_geometry is not None:
                gx, gy, gw, gh = self._windowed_geometry
                self._restoring_geometry = True
                try:
                    self.setGeometry(QRect(gx, gy, gw, gh))
                finally:
                    self._restoring_geometry = False
        self._position_hud_bar()
        self._emit_fullscreen_changed(False)
        get_announcer().announce(self, "已退出独立舞台全屏模式", urgency="polite")

    def toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.exit_fullscreen()
        else:
            self.enter_fullscreen()

    def allow_close(self) -> None:
        """供 ViewerApp 退出流程调用：放行窗口真实关闭。"""
        self._force_close = True

    # ------------------------- 悬停 HUD 条 -------------------------

    def _position_hud_bar(self) -> None:
        w = max(0, self.width())
        h = max(0, self.height())
        if w <= 0 or h <= 0:
            return
        self._focus_ring.setGeometry(0, 0, w, h)
        self._focus_ring.raise_()
        margin_x = min(HUD_MARGIN_X, max(4, w // 16))
        bar_w = max(min(w - 2 * margin_x, 860), min(w - 2 * margin_x, 280))
        bar_w = max(0, min(bar_w, w - 2 * margin_x))
        bar_h = self.hud_bar.height()
        bx = max(margin_x, (w - bar_w) // 2)
        by = max(4, h - bar_h - HUD_MARGIN_BOTTOM)
        self.hud_bar.setGeometry(bx, by, bar_w, bar_h)
        self.hud_bar.raise_()

    def _has_window_focus(self) -> bool:
        if self.hasFocus():
            return True
        if self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            return self.focusWidget() is self
        return False

    def _has_hud_focus(self) -> bool:
        if not self.hud_bar.isVisible():
            return False
        fw = QApplication.focusWidget()
        if fw is not None:
            return fw is self.hud_bar or self.hud_bar.isAncestorOf(fw)
        if self.testAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen):
            local_fw = self.focusWidget()
            return local_fw is not None and (
                local_fw is self.hud_bar or self.hud_bar.isAncestorOf(local_fw)
            )
        return False

    def _sync_focus_ring(self) -> None:
        show_ring = self._has_window_focus() and not self.hud_bar.isVisible()
        if self._focus_ring.isVisible() != show_ring:
            self._focus_ring.setVisible(show_ring)
        if show_ring:
            self._focus_ring.setGeometry(self.rect())
            self._focus_ring.raise_()
            self._focus_ring.update()

    def is_focus_ring_visible(self) -> bool:
        """返回窗口级焦点环当前是否处于可见状态。"""
        return self._focus_ring.isVisible()

    def reveal_hud_for_keyboard(self, *, reverse: bool = False) -> None:
        """键盘显式呼出 HUD 并聚焦首/末控制按钮，停用空闲自动隐藏。"""
        self.show_hud(auto_hide=False)
        target = self.btn_close if reverse else self.btn_next_source
        reason = Qt.FocusReason.BacktabFocusReason if reverse else Qt.FocusReason.TabFocusReason
        target.setFocus(reason)
        self._sync_focus_ring()

    def _on_hud_focus_changed(self) -> None:
        try:
            if (
                self.hud_bar.isVisible()
                and not self._has_hud_focus()
                and not self._is_cursor_over_hud()
            ):
                self._hud_hide_timer.start()
            self._sync_focus_ring()
        except RuntimeError:
            pass

    def _handle_pointer_hover(self) -> None:
        if self._ignore_hover_cursor_pos is not None:
            if QCursor.pos() == self._ignore_hover_cursor_pos:
                return
            self._ignore_hover_cursor_pos = None
        self.show_hud(auto_hide=True)

    def show_hud(self, *, auto_hide: bool = True) -> None:
        self._ignore_hover_cursor_pos = None
        self._position_hud_bar()
        if not self.hud_bar.isVisible():
            self.hud_bar.setVisible(True)
            self.hud_bar.raise_()
        if auto_hide and not self._has_hud_focus():
            self._hud_hide_timer.start()
        else:
            self._hud_hide_timer.stop()
        self._sync_focus_ring()

    def hide_hud(self) -> None:
        self._hud_hide_timer.stop()
        if self.hud_bar.isVisible():
            self.hud_bar.setVisible(False)
        self._sync_focus_ring()

    def _is_cursor_over_hud(self) -> bool:
        if not self.hud_bar.isVisible():
            return False
        return self.hud_bar.underMouse()

    def _on_hud_hide_timeout(self) -> None:
        if self._has_hud_focus():
            self._hud_hide_timer.stop()
            return
        if self._is_cursor_over_hud():
            self._hud_hide_timer.start()
            return
        self.hud_bar.setVisible(False)
        self._sync_focus_ring()

    # ------------------------- 回调分发 -------------------------

    def _handle_next_source(self) -> None:
        self.sig_next_source.emit()
        if self._on_next_source is not None:
            self._on_next_source()

    def _emit_fullscreen_changed(self, is_fs: bool) -> None:
        self.sig_fullscreen_changed.emit(is_fs)
        if self._on_fullscreen_changed is not None:
            self._on_fullscreen_changed(is_fs)

    def _emit_geometry_changed(self, geom: tuple[int, int, int, int]) -> None:
        self.sig_geometry_changed.emit(geom[0], geom[1], geom[2], geom[3])
        if self._on_geometry_changed is not None:
            self._on_geometry_changed(geom[0], geom[1], geom[2], geom[3])

    def _emit_closed(self) -> None:
        self.sig_closed.emit()
        if self._on_closed is not None:
            self._on_closed()

    # ------------------------- Qt 事件 -------------------------

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if watched is self.canvas and etype in (
            QEvent.Type.MouseMove,
            QEvent.Type.Enter,
        ):
            self._handle_pointer_hover()
        elif watched is self.hud_bar:
            if etype in (QEvent.Type.Enter, QEvent.Type.MouseMove):
                self.show_hud(auto_hide=False)
            elif etype == QEvent.Type.Leave:
                if not self._has_hud_focus():
                    self._hud_hide_timer.start()
        elif watched in self._hud_buttons:
            if etype == QEvent.Type.FocusIn:
                self.show_hud(auto_hide=False)
            elif etype == QEvent.Type.FocusOut:
                QTimer.singleShot(0, self._on_hud_focus_changed)
        return super().eventFilter(watched, event)

    def enterEvent(self, event: QEnterEvent) -> None:
        self._handle_pointer_hover()
        super().enterEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._handle_pointer_hover()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: object) -> None:
        if not self._recreating_window and QCursor.pos() != self._ignore_hover_cursor_pos:
            self._ignore_hover_cursor_pos = None
        if not self._has_hud_focus():
            self.hide_hud()
        super().leaveEvent(event)  # type: ignore[arg-type]

    def focusInEvent(self, event: QFocusEvent) -> None:
        super().focusInEvent(event)
        if event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
        ):
            self.reveal_hud_for_keyboard(
                reverse=event.reason() == Qt.FocusReason.BacktabFocusReason
            )
        else:
            self._sync_focus_ring()

    def focusOutEvent(self, event: QFocusEvent) -> None:
        super().focusOutEvent(event)
        self._sync_focus_ring()

    def focusNextPrevChild(self, next: bool) -> bool:
        if not self.hud_bar.isVisible():
            self.reveal_hud_for_keyboard(reverse=not next)
            return True
        return super().focusNextPrevChild(next)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if key == Qt.Key.Key_Escape:
            if self.is_fullscreen():
                self.exit_fullscreen()
                event.accept()
                return
            if self.hud_bar.isVisible():
                if self._has_hud_focus():
                    self.setFocus(Qt.FocusReason.OtherFocusReason)
                self.hide_hud()
                event.accept()
                return
        elif key == Qt.Key.Key_F11:
            self.toggle_fullscreen()
            event.accept()
            return
        elif key == Qt.Key.Key_H and mods == Qt.KeyboardModifier.NoModifier:
            if not self.hud_bar.isVisible():
                self.reveal_hud_for_keyboard(reverse=False)
            else:
                if self._has_hud_focus():
                    self.setFocus(Qt.FocusReason.OtherFocusReason)
                self.hide_hud()
            event.accept()
            return
        elif key == Qt.Key.Key_T and mods == Qt.KeyboardModifier.NoModifier:
            self.set_topmost(not self.is_topmost())
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._position_hud_bar()
        if (
            not self._restoring_geometry
            and self.isVisible()
            and not self.is_fullscreen()
            and not self.isMaximized()
        ):
            geom = self._capture_windowed_geometry()
            if geom is not None:
                self._emit_geometry_changed(geom)

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        if (
            not self._restoring_geometry
            and self.isVisible()
            and not self.is_fullscreen()
            and not self.isMaximized()
        ):
            geom = self._capture_windowed_geometry()
            if geom is not None:
                self._emit_geometry_changed(geom)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._position_hud_bar()
        if not self.is_fullscreen() and not self.isMaximized():
            self._capture_windowed_geometry()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.hide_hud()
        was_fs = self.is_fullscreen()
        if was_fs:
            self._is_fullscreen_state = False
            self._sync_fullscreen_button(False)
            self.showNormal()
            self._emit_fullscreen_changed(False)
        else:
            geom = self._capture_windowed_geometry()
            if geom is not None:
                self._emit_geometry_changed(geom)

        if self._force_close:
            event.accept()
            return

        # 仅隐藏独立舞台窗口，不退出主程序、不断开活跃频道
        event.ignore()
        self.hide()
        self._emit_closed()

    def map_canvas_point(self, point: QPoint) -> QPoint:
        """辅助方法：将画布局部坐标映射为舞台窗口坐标。"""
        return self.canvas.mapTo(self, point)
