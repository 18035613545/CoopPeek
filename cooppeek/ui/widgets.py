# -*- coding: utf-8 -*-
"""可复用高级 UI 组件：状态圆点、语义徽章、自绘零分配 VideoCanvas 与 KOOK 风格列表行。"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Literal

import numpy as np
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleEvent,
    QColor,
    QFocusEvent,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtGui import Qt as QtGuiQt
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOption,
    QVBoxLayout,
    QWidget,
)

from cooppeek.media.capture import FrameBGR
from cooppeek.ui import tokens as T
from cooppeek.viewer.hotkeys import parse_hotkey_string

Urgency = Literal["polite", "assertive"]

_STATUS_COLOR: dict[str, str] = {
    "online": T.STATUS_ONLINE,
    "ok": T.STATUS_ONLINE,
    "receiving": T.STATUS_ONLINE,
    "busy": T.STATUS_BUSY,
    "connecting": T.STATUS_BUSY,
    "warn": T.STATUS_BUSY,
    "auth": T.STATUS_ERROR,
    "kicked": T.STATUS_ERROR,
    "tls_blocked": T.STATUS_BUSY,
    "error": T.STATUS_ERROR,
    "offline": T.STATUS_OFFLINE,
    "disconnected": T.STATUS_OFFLINE,
    "local": T.STATUS_OFFLINE,
}

_STATUS_A11Y_LABEL: dict[str, str] = {
    "online": "状态：在线",
    "ok": "状态：正常",
    "receiving": "状态：在线接收中",
    "busy": "状态：忙碌或连接中",
    "connecting": "状态：正在连接",
    "warn": "状态：警告",
    "auth": "状态：需要登录",
    "kicked": "状态：已被移出",
    "tls_blocked": "状态：证书待确认",
    "error": "状态：错误",
    "offline": "状态：离线",
    "disconnected": "状态：已断开",
    "local": "状态：仅本机",
}

_PILL_STYLE: dict[str, tuple[str, str]] = {
    "neutral": (T.TONE_NEUTRAL_BG, T.FG_SECONDARY),
    "accent": (T.ACCENT_MUTED, T.ACCENT_TEXT),
    "online": (T.TONE_ONLINE_BG, T.STATUS_ONLINE),
    "busy": (T.TONE_BUSY_BG, T.STATUS_BUSY),
    "error": (T.TONE_ERROR_BG, T.STATUS_ERROR),
}

_TONE_A11Y_LABEL: dict[str, str] = {
    "neutral": "状态",
    "accent": "提示",
    "online": "正常",
    "busy": "处理中",
    "error": "错误",
}

_TONE_MARKER: dict[str, str] = {
    "error": "[错误] ",
    "busy": "[提示] ",
}

_CHANNEL_STATUS_TEXT: dict[str, str] = {
    "online": "在线",
    "ok": "在线",
    "receiving": "在线接收中",
    "busy": "连接中",
    "connecting": "正在连接",
    "warn": "连接波动",
    "auth": "需要登录",
    "kicked": "已被移出",
    "tls_blocked": "证书待确认",
    "error": "连接异常",
    "offline": "离线",
    "disconnected": "已断开",
}


def channel_status_label(status: str, *, auth_required: bool = False) -> str:
    """将频道内部状态枚举统一映射为中文展示文案。"""
    if auth_required:
        return _CHANNEL_STATUS_TEXT["auth"]
    return _CHANNEL_STATUS_TEXT.get(status, status or "未知状态")


def paint_focus_ring(
    painter: QPainter,
    rect: QRect | QRectF,
    *,
    radius: float = float(T.RADIUS_SM),
    color: str = T.FOCUS_RING_COLOR,
    width: int = T.FOCUS_RING_WIDTH,
    offset: int = T.FOCUS_RING_OFFSET,
    inner_color: str | None = None,
) -> None:
    """在自绘控件外缘绘制统一高对比度焦点环（WCAG 2.2 SC 2.4.7 / 1.4.11 / C40）。"""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    base = QRectF(rect)
    if inner_color:
        inner_rect = base.adjusted(-0.5, -0.5, 0.5, 0.5)
        painter.setPen(QPen(QColor(inner_color), 1.0))
        painter.drawRoundedRect(inner_rect, radius + 0.5, radius + 0.5)

    expand = float(offset) + (float(width) / 2.0)
    ring_rect = base.adjusted(-expand, -expand, expand, expand)
    ring_radius = radius + expand
    painter.setPen(QPen(QColor(color), float(width)))
    painter.drawRoundedRect(ring_rect, ring_radius, ring_radius)
    painter.restore()


def plain_label(
    text: str = "",
    parent: QWidget | None = None,
    *,
    role: str = "",
    word_wrap: bool = False,
) -> QLabel:
    """创建强制 `Qt.TextFormat.PlainText` 模式的 QLabel，防止不可信文本触发 Qt 富文本解析。"""
    lbl = QLabel(text, parent)
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    if role:
        lbl.setProperty("role", role)
    if word_wrap:
        lbl.setWordWrap(True)
    return lbl


def plain_tooltip(text: str) -> str:
    """将纯文本转为 Qt 安全富文本片段，防止 tooltip 触发未转义 HTML 解析或外部资源加载。"""
    if not text:
        return ""
    return QtGuiQt.convertFromPlainText(text)


def confirm_plain_question(
    parent: QWidget | None,
    title: str,
    text: str,
    buttons: QMessageBox.StandardButton = (
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    ),
    default_button: QMessageBox.StandardButton = QMessageBox.StandardButton.No,
) -> QMessageBox.StandardButton:
    """弹出强制 `Qt.TextFormat.PlainText` 的确认对话框，防止不可信文案触发富文本解析。"""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(buttons)
    box.setDefaultButton(default_button)
    return QMessageBox.StandardButton(box.exec())


def bind_accessible_label(
    label_text: str,
    widget: QWidget,
    *,
    description: str = "",
    accessible_name: str = "",
    role: str = "",
    parent: QWidget | None = None,
) -> QLabel:
    """创建可见标签并绑定无障碍名称/说明（QLabel.setBuddy + setAccessibleName/Description）。"""
    label = plain_label(
        label_text,
        parent if parent is not None else widget.parentWidget(),
        role=role,
    )
    label.setBuddy(widget)
    name = (accessible_name or label_text.rstrip(":：")).strip()
    if name:
        widget.setAccessibleName(name)
    if description:
        widget.setAccessibleDescription(description)
    return label


class LabeledField(QWidget):
    """纵向「可见标签 + 输入控件」组合容器，防止紧凑横向行内标签缺失或被裁剪。"""

    def __init__(
        self,
        label_text: str,
        widget: QWidget,
        *,
        description: str = "",
        accessible_name: str = "",
        label_role: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "transparent")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.label = bind_accessible_label(
            label_text,
            widget,
            description=description,
            accessible_name=accessible_name,
            role=label_role,
            parent=self,
        )
        self.widget = widget
        lay.addWidget(self.label)
        lay.addWidget(widget)


class IconButton(QPushButton):
    """图标或符号按钮：强制提供描述性无障碍名称，避免屏幕阅读器仅朗读 `+`/`?` 等符号。"""

    def __init__(
        self,
        icon_text: str,
        accessible_name: str,
        *,
        tooltip: str = "",
        variant: str = "",
        fixed_size: tuple[int, int] | None = None,
        description: str = "",
        parent: QWidget | None = None,
    ) -> None:
        name = accessible_name.strip()
        if not name:
            raise ValueError("IconButton 必须提供非空的 accessible_name")
        super().__init__(icon_text, parent)
        self.setAccessibleName(name)
        if description:
            self.setAccessibleDescription(description)
        self.setToolTip(plain_tooltip(tooltip or name))
        if variant:
            self.setProperty("variant", variant)
        if fixed_size is not None:
            self.setFixedSize(fixed_size[0], fixed_size[1])
        self.setCursor(Qt.CursorShape.PointingHandCursor)


def _safe_update_accessibility(event: QAccessibleEvent) -> None:
    """安全派发 QAccessibleEvent，在无障碍插件未启用的无头测试环境中静默兜底。"""
    try:
        QAccessible.updateAccessibility(event)
    except Exception:
        pass


class AccessibilityAnnouncer:
    """统一无障碍播报器：封装 QAccessible.updateAccessibility 并对高频重复消息去重。

    跨平台说明：
    - `assertive` 派发标准 `QAccessible.Event.Alert`，促使屏幕阅读器立即朗读；
    - `polite` 派发标准 `QAccessible.Event.DescriptionChanged`（或按需 `NameChanged`），
      在不抢占键盘焦点的前提下向辅助技术同步状态变化。
    """

    def __init__(
        self,
        *,
        min_interval_s: float = 1.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._recent: dict[tuple[int, str, str], float] = {}

    def reset(self) -> None:
        """清空去重缓存（主要供测试隔离使用）。"""
        self._recent.clear()

    def _prune(self, now: float) -> None:
        if len(self._recent) <= 64:
            return
        ttl = max(self._min_interval_s * 10.0, 60.0)
        expired = [k for k, ts in self._recent.items() if (now - ts) > ttl]
        for k in expired:
            self._recent.pop(k, None)

    def announce(
        self,
        target: QWidget | None,
        message: str,
        *,
        urgency: Urgency = "polite",
        force: bool = False,
    ) -> bool:
        """向屏幕阅读器播报消息；若与短时间内重复内容一致则跳过并返回 False。"""
        if target is None:
            return False
        text = message.strip()
        if not text:
            return False

        now = float(self._clock())
        key = (id(target), urgency, text)
        last_ts = self._recent.get(key)
        if not force and last_ts is not None and (now - last_ts) < self._min_interval_s:
            return False

        self._recent[key] = now
        self._prune(now)

        # 同步无障碍描述；若控件尚无无障碍名称则补齐，确保各平台读屏都能读出文本。
        try:
            target.setAccessibleDescription(text)
            if not target.accessibleName():
                target.setAccessibleName(text)
        except Exception:
            return False

        ev_type = (
            QAccessible.Event.Alert
            if urgency == "assertive"
            else QAccessible.Event.DescriptionChanged
        )
        _safe_update_accessibility(QAccessibleEvent(target, ev_type))
        return True

    def notify_name_changed(self, target: QWidget | None) -> None:
        """在控件的 accessibleName 变化后通知辅助技术刷新名称。"""
        if target is None:
            return
        _safe_update_accessibility(QAccessibleEvent(target, QAccessible.Event.NameChanged))


_DEFAULT_ANNOUNCER = AccessibilityAnnouncer()


def get_announcer() -> AccessibilityAnnouncer:
    """获取全局共享的无障碍播报器实例。"""
    return _DEFAULT_ANNOUNCER


class FocusGuard:
    """共享键盘焦点保护工具：在控件移除、隐藏或禁用前将焦点安全迁移至逻辑相邻控件。

    遵循 WCAG 2.2 SC 2.4.3（焦点顺序）Technique G59：
    - 仅当当前窗口焦点位于目标控件或其子树内时才迁移，绝不抢占外部焦点；
    - 支持可选的默认兜底候选生成器与复合控件焦点目标解包函数；
    - 轻量无全局状态，可在顶层窗口与弹窗之间直接复用，不引入循环导入。
    """

    def __init__(
        self,
        root: QWidget,
        *,
        default_fallbacks: Callable[[], Sequence[QWidget | None]] | None = None,
        unwrap_target: Callable[[QWidget | None], QWidget | None] | None = None,
    ) -> None:
        self._root = root
        self._default_fallbacks = default_fallbacks
        self._unwrap_target = unwrap_target

    def is_focus_within(self, widget: QWidget | None) -> bool:
        """判断当前窗口焦点是否位于指定控件或其子控件内。"""
        if widget is None:
            return False
        focused = self._root.focusWidget()
        if focused is None:
            return False
        return focused is widget or widget.isAncestorOf(focused)

    def _resolve_target(self, widget: QWidget | None) -> QWidget | None:
        if widget is None:
            return None
        if self._unwrap_target is not None:
            return self._unwrap_target(widget)
        return widget

    @staticmethod
    def _is_excluded(widget: QWidget, exclude: set[QWidget]) -> bool:
        for ex in exclude:
            if widget is ex or ex.isAncestorOf(widget):
                return True
        return False

    def is_focusable_target(self, widget: QWidget | None, *, exclude: set[QWidget]) -> bool:
        """判断候选控件当前是否可见、可用、可接收键盘焦点且不在排除集合内。"""
        if widget is None:
            return False
        if self._is_excluded(widget, exclude):
            return False
        if not widget.isEnabled() or widget.isHidden() or not widget.isVisibleTo(self._root):
            return False
        return widget.focusPolicy() != Qt.FocusPolicy.NoFocus

    def pick_target(
        self,
        candidates: Sequence[QWidget | None],
        *,
        exclude: set[QWidget],
    ) -> QWidget | None:
        """按候选列表与默认兜底列表顺序挑出首个可聚焦目标。"""
        fallbacks: Sequence[QWidget | None] = (
            self._default_fallbacks() if self._default_fallbacks is not None else ()
        )
        for cand in (*candidates, *fallbacks):
            target = self._resolve_target(cand)
            if self.is_focusable_target(target, exclude=exclude):
                return target
        return None

    def relocate_focus_if_within(
        self,
        losing: QWidget | Sequence[QWidget],
        candidates: Sequence[QWidget | None] = (),
    ) -> bool:
        """焦点位于即将移除、隐藏或禁用的控件内时，将焦点迁移至逻辑相邻或兜底控件。"""
        losing_list = [losing] if isinstance(losing, QWidget) else list(losing)
        if not any(self.is_focus_within(w) for w in losing_list):
            return False
        target = self.pick_target(candidates, exclude=set(losing_list))
        if target is not None:
            target.setFocus(Qt.FocusReason.OtherFocusReason)
            return True
        return False

    def safe_set_enabled(
        self,
        widget: QWidget,
        enabled: bool,
        fallbacks: Sequence[QWidget | None] = (),
    ) -> None:
        """在禁用控件前先检查并迁移焦点，避免焦点滞留在被禁用的控件上。"""
        if not enabled:
            self.relocate_focus_if_within(widget, fallbacks)
        widget.setEnabled(enabled)

    def safe_set_visible(
        self,
        widget: QWidget,
        visible: bool,
        fallbacks: Sequence[QWidget | None] = (),
    ) -> None:
        """在隐藏控件或其容器前先检查并迁移焦点，避免焦点丢失。"""
        if not visible:
            self.relocate_focus_if_within(widget, fallbacks)
        widget.setVisible(visible)


class ValidationBanner(QFrame):
    """可复用表单校验与结果提示条：提供非颜色前缀/图标、目标聚焦与读屏播报。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        announcer: AccessibilityAnnouncer | None = None,
    ) -> None:
        super().__init__(parent)
        self._announcer = announcer if announcer is not None else get_announcer()
        self._severity = ""
        self._target: QWidget | None = None
        self._on_action: Callable[[], None] | None = None
        self._desc_target: QWidget | None = None
        self._saved_target_desc: str | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(6)

        self._icon_lbl = plain_label("", self, role="small-bold")
        self._icon_lbl.setMinimumWidth(14)
        self._icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._icon_lbl, 0, Qt.AlignmentFlag.AlignTop)

        self._text_lbl = plain_label("", self, role="muted", word_wrap=True)
        lay.addWidget(self._text_lbl, 1)

        self._action_btn = QPushButton("重试", self)
        self._action_btn.setAccessibleName("重试")
        self._action_btn.setProperty("variant", "row-action")
        self._action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._action_btn.setVisible(False)
        self._action_btn.clicked.connect(self._handle_action)
        lay.addWidget(self._action_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.setVisible(False)

    def _handle_action(self) -> None:
        cb = self._on_action
        if cb is not None:
            cb()

    def _apply_tone(self, severity: Literal["error", "success"]) -> None:
        if severity == "error":
            bg, fg = T.TONE_ERROR_BG, T.STATUS_ERROR
            icon = "✕"
        else:
            bg, fg = T.TONE_ONLINE_BG, T.STATUS_ONLINE
            icon = "✓"
        self.setStyleSheet(
            f"ValidationBanner {{ background-color: {bg}; border: 1px solid {fg}; "
            f"border-radius: {T.RADIUS_SM}px; }}"
        )
        self._icon_lbl.setText(icon)
        self._icon_lbl.setStyleSheet(f"color: {fg}; font-weight: 700; background: transparent;")
        self._text_lbl.setStyleSheet(f"color: {fg}; background: transparent;")

    def _restore_target_description(self) -> None:
        """恢复先前写入错误描述前的目标控件无障碍说明，避免清除后残留旧错误。"""
        target = self._desc_target
        saved = self._saved_target_desc
        self._desc_target = None
        self._saved_target_desc = None
        if target is None or saved is None:
            return
        try:
            target.setAccessibleDescription(saved)
        except RuntimeError:
            pass

    def _show_message(
        self,
        severity: Literal["error", "success"],
        message: str,
        *,
        target: QWidget | None = None,
        focus_target: bool = False,
        announce: bool = True,
        action_text: str = "",
        on_action: Callable[[], None] | None = None,
    ) -> None:
        raw = message.strip()
        if not raw:
            self.clear_message()
            return
        is_error = severity == "error"
        if not is_error:
            self._restore_target_description()
        elif self._desc_target is not None and self._desc_target is not target:
            self._restore_target_description()
        prefix = "[错误]" if is_error else "[成功]"
        formatted = raw if raw.startswith(prefix) else "%s %s" % (prefix, raw)
        self._severity = severity
        self._target = target
        self._on_action = (
            on_action if (is_error and action_text.strip() and on_action is not None) else None
        )
        self._apply_tone(severity)
        self._text_lbl.setText(formatted)
        self.setAccessibleName(formatted)
        if self._on_action is not None:
            btn_txt = action_text.strip()
            self._action_btn.setText(btn_txt)
            self._action_btn.setAccessibleName(btn_txt)
            self._action_btn.setVisible(True)
        else:
            self._action_btn.setText("重试")
            self._action_btn.setAccessibleName("重试")
            self._action_btn.setVisible(False)
        self.setVisible(True)

        if target is not None and is_error:
            if self._desc_target is not target:
                self._saved_target_desc = target.accessibleDescription()
                self._desc_target = target
            target.setAccessibleDescription(formatted)
            if focus_target:
                target.setFocus(Qt.FocusReason.OtherFocusReason)

        if announce:
            urgency: Urgency = "assertive" if is_error else "polite"
            self._announcer.announce(self, formatted, urgency=urgency)

    def show_error(
        self,
        message: str,
        *,
        target: QWidget | None = None,
        focus_target: bool = True,
        announce: bool = True,
        action_text: str = "",
        on_action: Callable[[], None] | None = None,
    ) -> None:
        """展示错误提示（带 [错误] 前缀与图标），可选聚焦失败控件、提供重试动作并立即播报。"""
        self._show_message(
            "error",
            message,
            target=target,
            focus_target=focus_target,
            announce=announce,
            action_text=action_text,
            on_action=on_action,
        )

    def show_success(
        self,
        message: str,
        *,
        target: QWidget | None = None,
        announce: bool = True,
    ) -> None:
        """展示成功提示（带 [成功] 前缀与图标），不抢占焦点并温和播报。"""
        self._show_message("success", message, target=target, announce=announce)

    def clear_message(self) -> None:
        """清空并隐藏校验提示条，并恢复先前目标控件的无障碍描述。"""
        self._restore_target_description()
        self._severity = ""
        self._target = None
        self._on_action = None
        self._action_btn.setText("重试")
        self._action_btn.setVisible(False)
        self._icon_lbl.setText("")
        self._text_lbl.setText("")
        self.setAccessibleName("")
        self.setVisible(False)

    def text(self) -> str:
        """返回当前展示文本，兼容原有 QLabel.text() 调用习惯。"""
        return self._text_lbl.text()

    def severity(self) -> str:
        """返回当前语义级别：'error'、'success' 或空串。"""
        return self._severity

    def target_widget(self) -> QWidget | None:
        """返回当前关联的输入控件。"""
        return self._target


class StatusBarMessage(QWidget):
    """可复用底部状态栏语义消息组件：非颜色前缀/图标 + 不抢焦点无障碍播报。"""

    def __init__(
        self,
        initial_text: str = "就绪",
        *,
        parent: QWidget | None = None,
        announcer: AccessibilityAnnouncer | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self._announcer = announcer if announcer is not None else get_announcer()
        self._error = False
        self._last_text: str | None = None
        self._last_error: bool | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self._icon_lbl = plain_label("", self, role="tiny")
        self._icon_lbl.setMinimumWidth(12)
        self._icon_lbl.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Minimum)
        self._icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._icon_lbl)

        self._text_lbl = plain_label("", self, role="muted")
        self._text_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
        lay.addWidget(self._text_lbl, 1)

        self.set_message(initial_text, error=False, announce=False)

    def set_message(self, msg: str, *, error: bool = False, announce: bool = True) -> None:
        """更新状态栏消息；error=True 时自动添加 [错误] 前缀与错误图标，永不抢占焦点。"""
        err_flag = bool(error)
        raw = msg.strip()
        if err_flag:
            display = raw if raw.startswith("[错误]") else "[错误] %s" % raw
        else:
            display = raw

        error_changed = err_flag != self._last_error
        text_changed = display != self._last_text
        if not error_changed and not text_changed:
            return

        self._error = err_flag
        if error_changed:
            self._last_error = err_flag
            if err_flag:
                icon = "✕"
                fg = T.STATUS_ERROR
            else:
                icon = "●"
                fg = T.FG_SECONDARY
            self._icon_lbl.setText(icon)
            self._icon_lbl.setStyleSheet(f"color: {fg}; font-weight: 700; background: transparent;")
            self._text_lbl.setStyleSheet(f"color: {fg}; background: transparent;")

        if text_changed:
            self._last_text = display
            self._text_lbl.setText(display)
            self.setAccessibleName(display)

        if announce and display:
            self._announcer.announce(
                self,
                display,
                urgency="assertive" if self._error else "polite",
            )

    def text(self) -> str:
        """返回当前状态栏展示文本。"""
        return self._text_lbl.text()

    def is_error(self) -> bool:
        """返回当前是否处于错误态。"""
        return self._error


class StatusDot(QWidget):
    """抗锯齿状态圆点，用于频道轨、成员在线态与服务指示（带语义无障碍名称）。"""

    def __init__(
        self,
        state: str = "offline",
        size: int = T.STATUS_DOT,
        parent: QWidget | None = None,
        *,
        accessible_prefix: str = "",
    ) -> None:
        super().__init__(parent)
        self._state = state
        self._accessible_prefix = accessible_prefix.strip()
        self._color = QColor(_STATUS_COLOR.get(state, T.STATUS_OFFLINE))
        self._size = max(5, int(size))
        self.setFixedSize(self._size + 2, self._size + 2)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAccessibleName(self._format_accessible_name(state))

    def _format_accessible_name(self, state: str) -> str:
        base = _STATUS_A11Y_LABEL.get(state, "状态：%s" % state)
        if self._accessible_prefix:
            return "%s %s" % (self._accessible_prefix, base)
        return base

    def set_state(self, state: str) -> None:
        col = QColor(_STATUS_COLOR.get(state, T.STATUS_OFFLINE))
        changed_visual = col != self._color or state != self._state
        self._state = state
        self._color = col
        new_name = self._format_accessible_name(state)
        if new_name != self.accessibleName():
            self.setAccessibleName(new_name)
            get_announcer().notify_name_changed(self)
        if changed_visual:
            self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._color)
        offset = (self.width() - self._size) / 2.0
        ox, oy = int(offset), int(offset)
        p.drawEllipse(ox, oy, self._size, self._size)

        # 对错误/忙碌态叠加非颜色几何标记，降低色弱用户误判风险。
        if self._state in ("error", "auth") and self._size >= 7:
            p.setPen(QPen(QColor(T.BG_DEEP), 1.2))
            pad = max(2, self._size // 4)
            p.drawLine(ox + pad, oy + pad, ox + self._size - pad, oy + self._size - pad)
            p.drawLine(ox + self._size - pad, oy + pad, ox + pad, oy + self._size - pad)
        elif self._state in ("busy", "connecting", "warn") and self._size >= 7:
            p.setPen(QPen(QColor(T.BG_DEEP), 1.2))
            mid_y = oy + self._size // 2
            pad = max(2, self._size // 4)
            p.drawLine(ox + pad, mid_y, ox + self._size - pad, mid_y)


class PillBadge(QLabel):
    """圆角紧凑状态徽章（编码/FPS/延迟/成员角色），支持语义无障碍名称与可选非颜色标记。"""

    def __init__(
        self,
        text: str = "",
        tone: str = "neutral",
        parent: QWidget | None = None,
        *,
        show_tone_marker: bool = False,
    ) -> None:
        super().__init__("", parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._raw_text = text
        self._tone = ""
        self._show_tone_marker = bool(show_tone_marker)
        self._init_done = False
        self.set_tone(tone)
        self._init_done = True

    def _display_text(self) -> str:
        raw = self._raw_text
        if not self._show_tone_marker or not raw:
            return raw
        marker = _TONE_MARKER.get(self._tone, "")
        if marker and not raw.startswith(marker.strip()):
            return "%s%s" % (marker, raw)
        return raw

    def _sync_text_and_a11y(self) -> None:
        super().setText(self._display_text())
        tone_label = _TONE_A11Y_LABEL.get(self._tone, "状态")
        new_name = "%s：%s" % (tone_label, self._raw_text) if self._raw_text else tone_label
        if new_name != self.accessibleName():
            self.setAccessibleName(new_name)
            if self._init_done:
                get_announcer().notify_name_changed(self)

    def setText(self, text: str) -> None:
        self._raw_text = text
        self._sync_text_and_a11y()

    def set_tone(self, tone: str) -> None:
        if tone == self._tone and self._init_done:
            return
        self._tone = tone
        bg, fg = _PILL_STYLE.get(tone, _PILL_STYLE["neutral"])
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; "
            f"border-radius: {T.RADIUS_XS}px; padding: 2px 7px; font-weight: 600;"
        )
        self._sync_text_and_a11y()


class SectionCard(QFrame):
    """带标题与右侧附加区的高质感卡片容器。"""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "card")
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(T.SP_L, T.SP_M, T.SP_L, T.SP_L)
        self._root.setSpacing(T.SP_M)

        self.header_row = QHBoxLayout()
        self.header_row.setSpacing(T.SP_S)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        self.title_label = plain_label(title, self, role="heading")
        title_box.addWidget(self.title_label)
        if subtitle:
            sub = plain_label(subtitle, self, role="hint", word_wrap=True)
            title_box.addWidget(sub)
        self.header_row.addLayout(title_box, 1)
        self._root.addLayout(self.header_row)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(T.SP_S)
        self._root.addLayout(self.body)


class CollapsibleSection(QWidget):
    """可折叠高级设置区：基于原生可勾选 QPushButton，支持键盘空格/回车展开与无障碍播报。"""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        *,
        expanded: bool = False,
        description: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "transparent")
        self._title = title.strip()
        self._expanded = bool(expanded)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 4, 0, 0)
        root.setSpacing(T.SP_S)

        self.toggle_btn = QPushButton(self)
        self.toggle_btn.setProperty("variant", "ghost")
        self.toggle_btn.setCheckable(True)
        self.toggle_btn.setChecked(self._expanded)
        self.toggle_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_btn.setStyleSheet("QPushButton { text-align: left; font-weight: 600; }")
        if description:
            self.toggle_btn.setAccessibleDescription(description)
        self.toggle_btn.toggled.connect(self._on_toggled)
        root.addWidget(self.toggle_btn, 0, Qt.AlignmentFlag.AlignLeft)

        self.content = QWidget(self)
        self.content.setProperty("role", "transparent")
        self.body = QVBoxLayout(self.content)
        self.body.setContentsMargins(12, 4, 0, 4)
        self.body.setSpacing(T.SP_S)
        self.content.setVisible(self._expanded)
        root.addWidget(self.content)

        self._sync_header(notify=False)

    def _sync_header(self, *, notify: bool = True) -> None:
        arrow = "▾" if self._expanded else "▸"
        action = "收起" if self._expanded else "展开"
        self.toggle_btn.setText("%s %s" % (arrow, self._title))
        acc_name = "%s%s" % (action, self._title)
        if acc_name != self.toggle_btn.accessibleName():
            self.toggle_btn.setAccessibleName(acc_name)
            if notify:
                get_announcer().notify_name_changed(self.toggle_btn)

    def _on_toggled(self, checked: bool) -> None:
        self._expanded = bool(checked)
        self.content.setVisible(self._expanded)
        self._sync_header(notify=True)
        self.toggled.emit(self._expanded)

    def is_expanded(self) -> bool:
        """返回当前高级区域是否处于展开状态。"""
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        """以编程方式展开或折叠内容区，保持按钮状态与无障碍名称同步。"""
        flag = bool(expanded)
        if flag != self.toggle_btn.isChecked():
            self.toggle_btn.setChecked(flag)
        else:
            self._expanded = flag
            self.content.setVisible(flag)
            self._sync_header(notify=False)


class ChannelRailButton(QWidget):
    """左侧 KOOK/Discord 频道图标轨单槽（含左侧激活条与右下在线圆点）。"""

    clicked = Signal()

    def __init__(
        self,
        label: str,
        tooltip: str = "",
        status: str = "offline",
        active: bool = False,
        auth_required: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setMinimumSize(T.ICON_RAIL_W - 2, 46)
        self.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Minimum)
        self._tooltip = tooltip
        safe_tip = plain_tooltip(tooltip)
        self.setToolTip(safe_tip)

        self._label = label.strip() or "未命名频道"
        self._status = status
        self._active = bool(active)
        self._auth_required = bool(auth_required) or status == "auth"
        self._metrics_synced = False

        pt = self.font().pointSizeF()
        scale = (
            max(T.TEXT_SCALE_MIN, min(T.TEXT_SCALE_MAX, pt / T.FS_BODY_PT))
            if pt > 0.0
            else T.TEXT_SCALE_MIN
        )
        btn_side = max(38, int(round(38 * scale)))
        badge_side = max(16, int(round(16 * scale)))

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 4, 4, 4)
        lay.setSpacing(7)

        self._indicator = QFrame(self)
        self._indicator.setProperty("role", "rail-indicator")
        self._indicator.setFixedSize(3, 24 if self._active else 0)
        lay.addWidget(self._indicator, 0, Qt.AlignmentFlag.AlignVCenter)

        self._monogram = (label.strip()[:2] or "?").upper()
        self._btn = QPushButton(self._monogram, self)
        self._btn.setProperty("variant", "rail-icon")
        self._btn.setCheckable(True)
        self._btn.setChecked(self._active)
        self._btn.setMinimumSize(btn_side, btn_side)
        self._btn.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.setToolTip(safe_tip)
        self._btn.clicked.connect(self._on_btn_clicked)
        lay.addWidget(self._btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._dot = StatusDot(status, size=8, parent=self)
        self._dot.raise_()

        self._auth_badge = plain_label("!", self, role="rail-badge")
        self._auth_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._auth_badge.setMinimumSize(badge_side, badge_side)
        self._auth_badge.resize(badge_side, badge_side)
        self._auth_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._auth_badge.setVisible(self._auth_required)
        self._auth_badge.raise_()
        self._refresh_accessible_name()

    def _sync_font_metrics(self) -> None:
        if self._metrics_synced:
            return
        self._metrics_synced = True
        btn_fm = self._btn.fontMetrics()
        btn_side = max(
            38,
            self._btn.minimumWidth(),
            btn_fm.height() + 10,
            btn_fm.horizontalAdvance(self._monogram) + 12,
        )
        if self._btn.minimumWidth() != btn_side or self._btn.minimumHeight() != btn_side:
            self._btn.setMinimumSize(btn_side, btn_side)

        badge_fm = self._auth_badge.fontMetrics()
        badge_side = max(
            16,
            self._auth_badge.minimumWidth(),
            badge_fm.height() + 4,
            badge_fm.horizontalAdvance("!") + 8,
        )
        if (
            self._auth_badge.minimumWidth() != badge_side
            or self._auth_badge.minimumHeight() != badge_side
        ):
            self._auth_badge.setMinimumSize(badge_side, badge_side)
            self._auth_badge.resize(badge_side, badge_side)
        if badge_side > 16:
            self._auth_badge.setStyleSheet(f"border-radius: {badge_side // 2}px;")

    def _position_overlays(self) -> None:
        btn_geo = self._btn.geometry()
        if btn_geo.width() <= 0 or btn_geo.height() <= 0:
            return
        max_dot_x = max(0, self.width() - self._dot.width())
        max_dot_y = max(0, self.height() - self._dot.height())
        dot_x = min(max_dot_x, max(0, btn_geo.right() - self._dot.width() + 2))
        dot_y = min(max_dot_y, max(0, btn_geo.bottom() - self._dot.height() + 2))
        self._dot.move(dot_x, dot_y)
        self._dot.raise_()

        badge_sz = self._auth_badge.sizeHint().expandedTo(self._auth_badge.minimumSize())
        if self._auth_badge.size() != badge_sz:
            self._auth_badge.resize(badge_sz)
        max_badge_x = max(0, self.width() - self._auth_badge.width())
        max_badge_y = max(0, self.height() - self._auth_badge.height())
        badge_x = min(max_badge_x, max(0, btn_geo.right() - self._auth_badge.width() + 2))
        badge_y = min(max_badge_y, max(0, btn_geo.top() - 2))
        self._auth_badge.move(badge_x, badge_y)
        if self._auth_required:
            self._auth_badge.raise_()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._position_overlays()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_font_metrics()
        self._position_overlays()

    def _on_btn_clicked(self) -> None:
        # 重复点击当前活跃频道按钮时保持原生选中态，避免脱离互斥组时被本地反选
        if self._active and not self._btn.isChecked():
            self._btn.setChecked(True)
        self.clicked.emit()

    def _refresh_accessible_name(self) -> None:
        status_text = channel_status_label(self._status, auth_required=self._auth_required)
        suffix = "（当前频道）" if self._active else ""
        acc_name = "%s · %s%s" % (self._label, status_text, suffix)
        if acc_name != self.accessibleName():
            self.setAccessibleName(acc_name)
        if acc_name != self._btn.accessibleName():
            self._btn.setAccessibleName(acc_name)
            get_announcer().notify_name_changed(self._btn)

    def set_state(
        self,
        status: str,
        active: bool,
        tooltip: str = "",
        auth_required: bool = False,
    ) -> None:
        active_flag = bool(active)
        auth_flag = bool(auth_required) or status == "auth"
        active_changed = active_flag != self._active
        status_changed = status != self._status
        auth_changed = auth_flag != self._auth_required

        if active_changed:
            self._active = active_flag
            self._indicator.setFixedHeight(24 if active_flag else 0)
        if self._btn.isChecked() != active_flag:
            self._btn.setChecked(active_flag)

        if status_changed:
            self._status = status
            self._dot.set_state(status)

        if auth_changed:
            self._auth_required = auth_flag
            self._auth_badge.setVisible(auth_flag)
            self._position_overlays()

        if tooltip and tooltip != self._tooltip:
            self._tooltip = tooltip
            safe_tip = plain_tooltip(tooltip)
            self.setToolTip(safe_tip)
            self._btn.setToolTip(safe_tip)

        if active_changed or status_changed or auth_changed:
            self._refresh_accessible_name()


class SourceRow(QAbstractButton):
    """画面源切换行（房主画面 / 队友共享流），基于原生 QAbstractButton 提供键盘与无障碍语义。"""

    selected = Signal(str)

    def __init__(
        self,
        source_id: str,
        title: str,
        detail: str,
        active: bool = False,
        live: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.source_id = source_id
        self._title = title
        self._detail = detail
        self._active = bool(active)
        self._live = bool(live)

        self.setCheckable(True)
        self.setChecked(self._active)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setText(title)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.setProperty("role", "row")
        self.setProperty("selected", "true" if self._active else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(8)

        self._dot = StatusDot("online" if self._live else "offline", size=7, parent=self)
        self._dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self._dot)

        text_col = QVBoxLayout()
        text_col.setSpacing(1)
        self._title_lbl = plain_label(title, self, role="accent" if self._active else "row-title")
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._detail_lbl = plain_label(detail, self, role="hint")
        self._detail_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_col.addWidget(self._title_lbl)
        text_col.addWidget(self._detail_lbl)
        lay.addLayout(text_col, 1)

        self._badge = PillBadge("当前", tone="accent", parent=self)
        self._badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._badge.setVisible(self._active)
        lay.addWidget(self._badge)

        self.clicked.connect(self._on_clicked)

    def _apply_active_state(self, active: bool) -> None:
        active_flag = bool(active)
        changed = active_flag != self._active or self.isChecked() != active_flag
        self._active = active_flag
        if self.isChecked() != active_flag:
            self.setChecked(active_flag)
        self._badge.setVisible(active_flag)
        if not changed:
            return
        self.setProperty("selected", "true" if active_flag else "false")
        self._title_lbl.setProperty("role", "accent" if active_flag else "row-title")
        self.style().unpolish(self)
        self.style().polish(self)
        self._title_lbl.style().unpolish(self._title_lbl)
        self._title_lbl.style().polish(self._title_lbl)

    def set_state(
        self,
        title: str,
        detail: str,
        *,
        active: bool,
        live: bool,
    ) -> None:
        """原地更新画面源标题、状态点、选中态与无障碍属性，避免销毁重建导致键盘焦点丢失。"""
        if title != self._title:
            self._title = title
            self.setText(title)
            self._title_lbl.setText(title)
            self.setAccessibleName(title)
            get_announcer().notify_name_changed(self)

        if detail != self._detail:
            self._detail = detail
            self._detail_lbl.setText(detail)
            self.setAccessibleDescription(detail)

        live_flag = bool(live)
        if live_flag != self._live:
            self._live = live_flag
            self._dot.set_state("online" if live_flag else "offline")

        self._apply_active_state(active)

    def _on_clicked(self) -> None:
        # 画面源为单选切换：激活后保持选中态并同步动态属性，供 QSS 与无障碍状态一致
        self._apply_active_state(True)
        self.selected.emit(self.source_id)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # QAbstractButton 原生支持 Space 激活，这里补充 Enter/Return 与常规按钮一致
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        opt = QStyleOption()
        opt.initFrom(self)
        p = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, p, self)


class MemberRow(QFrame):
    """小队成员行：显示共享/观看状态，并提供一键「观看」或「邀请共享」按钮。"""

    def __init__(
        self,
        member_id: str,
        name: str,
        state: str,
        subtitle: str,
        *,
        action_text: str = "",
        on_action: Callable[[str], None] | None = None,
        action_enabled: bool = True,
        action_accessible_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.member_id = member_id
        self.action_btn: QPushButton | None = None
        self._name = name
        self._state = state
        self._subtitle = subtitle
        self._action_enabled = bool(action_enabled)
        self._action_accessible_name = action_accessible_name
        self._on_action: Callable[[str], None] | None = None
        self.setProperty("role", "row")

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(10, 6, 8, 6)
        self._layout.setSpacing(8)

        self._dot = StatusDot(state, size=7, parent=self)
        self._layout.addWidget(self._dot)

        col = QVBoxLayout()
        col.setSpacing(1)
        self._name_lbl = plain_label(name, self)
        self._name_lbl.setStyleSheet(
            f"color: {T.FG_PRIMARY}; font-weight: 500; background: transparent;"
        )
        self._sub_lbl = plain_label(subtitle, self, role="hint")
        col.addWidget(self._name_lbl)
        col.addWidget(self._sub_lbl)
        self._layout.addLayout(col, 1)

        self._sync_row_accessible_name(notify_a11y=False)
        self._sync_action_button(
            action_text=action_text,
            on_action=on_action,
            action_enabled=action_enabled,
            action_accessible_name=action_accessible_name,
            notify_a11y=False,
        )

    def _sync_row_accessible_name(self, *, notify_a11y: bool) -> None:
        """同步成员行整体的无障碍名称（含队友名与当前状态副标题）。"""
        row_acc = "%s，%s" % (self._name, self._subtitle) if self._subtitle else self._name
        if row_acc != self.accessibleName():
            self.setAccessibleName(row_acc)
            if notify_a11y:
                get_announcer().notify_name_changed(self)

    def _invoke_action(self) -> None:
        if self._on_action is not None:
            self._on_action(self.member_id)

    def _sync_action_button(
        self,
        *,
        action_text: str,
        on_action: Callable[[str], None] | None,
        action_enabled: bool,
        action_accessible_name: str = "",
        notify_a11y: bool,
    ) -> None:
        has_action = bool(action_text) and on_action is not None
        self._on_action = on_action if has_action else None
        self._action_enabled = bool(action_enabled) if has_action else False
        self._action_accessible_name = action_accessible_name if has_action else ""

        if has_action:
            if self.action_btn is None:
                btn = QPushButton(action_text, self)
                btn.setProperty("variant", "row-action")
                btn.setAutoDefault(True)
                btn.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(self._invoke_action)
                self._layout.addWidget(btn)
                self.action_btn = btn
            else:
                if self.action_btn.text() != action_text:
                    self.action_btn.setText(action_text)
                if self.action_btn.isHidden():
                    self.action_btn.setVisible(True)
            self.action_btn.setEnabled(self._action_enabled)
            override = action_accessible_name.strip()
            acc_name = override if override else "%s %s" % (action_text, self._name)
            if acc_name != self.action_btn.accessibleName():
                self.action_btn.setAccessibleName(acc_name)
                if notify_a11y:
                    get_announcer().notify_name_changed(self.action_btn)
        elif self.action_btn is not None:
            self.action_btn.setEnabled(False)
            if not self.action_btn.isHidden():
                self.action_btn.setVisible(False)

    def set_action_state(
        self,
        action_text: str,
        *,
        enabled: bool,
        action_accessible_name: str = "",
    ) -> None:
        """原地更新成员操作按钮文案、启用态与无障碍名称（供邀请冷却切换复用）。"""
        if self.action_btn is None or self._on_action is None:
            return
        self._sync_action_button(
            action_text=action_text,
            on_action=self._on_action,
            action_enabled=enabled,
            action_accessible_name=action_accessible_name,
            notify_a11y=True,
        )

    def set_state(
        self,
        name: str,
        state: str,
        subtitle: str,
        *,
        action_text: str = "",
        on_action: Callable[[str], None] | None = None,
        action_enabled: bool = True,
        action_accessible_name: str = "",
    ) -> None:
        """原地更新成员名称、状态点、副标题与操作按钮，避免销毁重建导致键盘焦点丢失。"""
        if name != self._name:
            self._name = name
            self._name_lbl.setText(name)
        if state != self._state:
            self._state = state
            self._dot.set_state(state)
        if subtitle != self._subtitle:
            self._subtitle = subtitle
            self._sub_lbl.setText(subtitle)
        self._sync_row_accessible_name(notify_a11y=True)
        self._sync_action_button(
            action_text=action_text,
            on_action=on_action,
            action_enabled=action_enabled,
            action_accessible_name=action_accessible_name,
            notify_a11y=True,
        )


class ToggleSwitch(QCheckBox):
    """KOOK/Discord 风格胶囊开关，兼容 QCheckBox 的 checked / toggled 接口。"""

    _TRACK_W = 36
    _TRACK_H = 20
    _RING_PAD = T.FOCUS_RING_WIDTH + T.FOCUS_RING_OFFSET

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(
            max(self._TRACK_W + 2 * self._RING_PAD, 42, T.MIN_TARGET_SIZE),
            max(self._TRACK_H + 2 * self._RING_PAD, 26, T.MIN_TARGET_SIZE),
        )

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        text_w = fm.horizontalAdvance(self.text()) if self.text() else 0
        track_outer_w = self._TRACK_W + 2 * self._RING_PAD
        total_w = track_outer_w + (T.SP_S + text_w if text_w else 0)
        total_h = max(self._TRACK_H + 2 * self._RING_PAD, fm.height() + 8)
        return QSize(total_w, total_h)

    def hitButton(self, pos: QPoint) -> bool:
        return self.rect().contains(pos)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        tw, th = self._TRACK_W, self._TRACK_H
        tx = self._RING_PAD
        ty = (self.height() - th) // 2
        checked = self.isChecked()
        enabled = self.isEnabled()

        track_rect = QRectF(float(tx), float(ty), float(tw), float(th))
        track_color = QColor(T.ACCENT if checked else T.BORDER_INPUT)
        if not enabled:
            track_color = QColor(T.BG_RAISED)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track_color)
        p.drawRoundedRect(track_rect, th / 2.0, th / 2.0)

        if self.hasFocus() and enabled:
            paint_focus_ring(p, track_rect, radius=th / 2.0)

        knob = 14
        kx = tx + (tw - knob - 3) if checked else tx + 3
        ky = ty + (th - knob) // 2
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(T.FG_ON_ACCENT if enabled else T.FG_DISABLED))
        p.drawEllipse(kx, ky, knob, knob)

        if self.text():
            p.setPen(QColor(T.FG_PRIMARY if enabled else T.FG_DISABLED))
            text_x = tx + tw + self._RING_PAD + T.SP_S
            text_rect = QRect(text_x, 0, max(0, self.width() - text_x), self.height())
            p.drawText(
                text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text()
            )


class _InlineBannerBase(QFrame):
    """内联横幅共享骨架：统一角色属性、徽章、标题/正文纵向布局、操作按钮工厂与默认隐藏态。"""

    def __init__(
        self,
        *,
        role: str,
        accessible_name: str,
        badge_text: str,
        badge_tone: str,
        title: str,
        show_tone_marker: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", role)
        self.setAccessibleName(accessible_name)

        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(14, 10, 14, 10)
        self._lay.setSpacing(10)

        self._badge = PillBadge(
            badge_text,
            tone=badge_tone,
            show_tone_marker=show_tone_marker,
            parent=self,
        )
        self._lay.addWidget(self._badge)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        self._title_lbl = plain_label(title, self, role="heading")
        self._body_lbl = plain_label("", self, role="muted", word_wrap=True)
        text_col.addWidget(self._title_lbl)
        text_col.addWidget(self._body_lbl)
        self._lay.addLayout(text_col, 1)

        self._focus_fallback_provider: (
            Callable[[], QWidget | Sequence[QWidget | None] | None] | None
        ) = None
        self.setVisible(False)

    def set_focus_fallback_provider(
        self,
        provider: Callable[[], QWidget | Sequence[QWidget | None] | None] | None,
    ) -> None:
        """注册横幅隐藏时的焦点兜底解析器，避免键盘焦点随横幅隐藏丢失。"""
        self._focus_fallback_provider = provider

    def _focused_widget(self) -> QWidget | None:
        win = self.window()
        focused = win.focusWidget() if win is not None else None
        if focused is None:
            focused = QApplication.focusWidget()
        return focused

    def _has_focus_within(self) -> bool:
        focused = self._focused_widget()
        if focused is None:
            return False
        return focused is self or self.isAncestorOf(focused)

    def _is_valid_focus_fallback(self, widget: QWidget | None) -> bool:
        if widget is None or widget is self or self.isAncestorOf(widget):
            return False
        if not widget.isEnabled() or widget.isHidden():
            return False
        win = self.window()
        if win is not None:
            if not widget.isVisibleTo(win):
                return False
        elif not widget.isVisible():
            return False
        return widget.focusPolicy() != Qt.FocusPolicy.NoFocus

    def _hide_preserving_focus(self, fallback_targets: Sequence[QWidget | None] = ()) -> None:
        """在隐藏横幅前，若键盘焦点位于横幅内部，先将焦点迁移到首个可用兜底控件。"""
        if self._has_focus_within():
            candidates: list[QWidget | None] = list(fallback_targets)
            if self._focus_fallback_provider is not None:
                provided = self._focus_fallback_provider()
                if isinstance(provided, QWidget):
                    candidates.append(provided)
                elif provided is not None:
                    candidates.extend(provided)
            for cand in candidates:
                if self._is_valid_focus_fallback(cand):
                    assert cand is not None
                    cand.setFocus(Qt.FocusReason.OtherFocusReason)
                    break
        self.setVisible(False)

    def _add_action_button(
        self,
        text: str,
        *,
        accessible_name: str,
        on_click: Callable[[], None],
        variant: str = "",
    ) -> QPushButton:
        """创建并插入横幅操作按钮：统一手型光标、键盘 autoDefault、样式变体与读屏名称。"""
        btn = QPushButton(text, self)
        if variant:
            btn.setProperty("variant", variant)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setAutoDefault(True)
        btn.setAccessibleName(accessible_name)
        btn.clicked.connect(on_click)
        self._lay.addWidget(btn)
        return btn


class ShareInviteBanner(_InlineBannerBase):
    """控制台内可键盘聚焦的共享邀请镜像横幅（配合非抢焦点 ShareInviteToast 使用）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            role="invite-banner",
            accessible_name="待处理共享邀请",
            badge_text="共享邀请",
            badge_tone="accent",
            title="队友请求看你的画面",
            show_tone_marker=False,
            parent=parent,
        )
        self._invites: list[tuple[str, str, str, Callable[[], None], Callable[[], None]]] = []
        self._announced_state: tuple[str, str, str, int] | None = None

        self.decline_btn = self._add_action_button(
            "暂不",
            accessible_name="暂不开启共享",
            on_click=self._on_decline_clicked,
        )
        self.accept_btn = self._add_action_button(
            "开启共享",
            accessible_name="接受邀请并开启共享",
            on_click=self._on_accept_clicked,
            variant="primary",
        )

    def add_invite(
        self,
        invite_id: str,
        requester: str,
        channel_name: str,
        on_accept: Callable[[], None],
        on_decline: Callable[[], None],
    ) -> None:
        self._invites = [item for item in self._invites if item[0] != invite_id]
        self._invites.append((invite_id, requester, channel_name, on_accept, on_decline))
        self._sync_view()

    def dismiss_invite(self, invite_id: str) -> None:
        before = len(self._invites)
        self._invites = [item for item in self._invites if item[0] != invite_id]
        if len(self._invites) != before:
            self._sync_view()

    def clear_invites(self) -> None:
        if self._invites:
            self._invites.clear()
            self._sync_view()

    def pending_count(self) -> int:
        return len(self._invites)

    def _sync_view(self) -> None:
        if not self._invites:
            prev = self._announced_state
            self._announced_state = None
            self.setAccessibleName("待处理共享邀请")
            self._hide_preserving_focus()
            if prev is not None:
                prev_ch = prev[2]
                close_msg = (
                    "频道「%s」共享邀请已关闭" % prev_ch if prev_ch else "待处理共享邀请已关闭"
                )
                get_announcer().announce(self, close_msg, urgency="polite")
            return
        iid, requester, channel_name, _acc, _dec = self._invites[0]
        count = len(self._invites)
        extra = "（另有 %d 条）" % (count - 1) if count > 1 else ""
        self._badge.setText("共享邀请%s" % extra)
        self._body_lbl.setText(
            "%s 在频道「%s」中邀请你开启屏幕共享（聚焦按钮后按 Enter/Space 执行，按 Esc 婉拒）。"
            % (requester, channel_name)
        )
        summary = "共享邀请（共 %d 条待处理）：%s 在频道「%s」中邀请你开启屏幕共享" % (
            count,
            requester,
            channel_name,
        )
        self.setAccessibleName(summary)
        self.setVisible(True)
        state = (iid, requester, channel_name, count)
        if state != self._announced_state:
            self._announced_state = state
            get_announcer().announce(self, summary, urgency="polite")

    def _resolve_current_invite(self, *, accept: bool) -> None:
        if not self._invites:
            return
        _iid, _req, _ch, on_accept, on_decline = self._invites.pop(0)
        self._sync_view()
        (on_accept if accept else on_decline)()

    def _on_accept_clicked(self) -> None:
        self._resolve_current_invite(accept=True)

    def _on_decline_clicked(self) -> None:
        self._resolve_current_invite(accept=False)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._invites and self._has_focus_within():
            self._on_decline_clicked()
            event.accept()
            return
        super().keyPressEvent(event)


class AuthBanner(_InlineBannerBase):
    """当前频道内联认证恢复横幅：提供「重新登录」与「切换账号」立即恢复入口。"""

    retry_clicked = Signal()
    switch_account_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            role="auth-banner",
            accessible_name="频道认证提示",
            badge_text="需要认证",
            badge_tone="error",
            title="频道需要登录",
            parent=parent,
        )
        self._state_key: tuple[bool, str, str] = (False, "", "")

        self.switch_btn = self._add_action_button(
            "切换账号",
            accessible_name="清除保存凭据并切换账号",
            on_click=self.switch_account_clicked.emit,
        )
        self.retry_btn = self._add_action_button(
            "重新登录",
            accessible_name="立即重新登录当前频道",
            on_click=self.retry_clicked.emit,
            variant="primary",
        )

    def show_auth(self, channel_name: str, message: str) -> None:
        clean_name = channel_name.strip() or "当前频道"
        clean_msg = message.strip() or "需要登录后观看"
        key = (True, clean_name, clean_msg)
        if key == self._state_key:
            return
        self._state_key = key
        self._title_lbl.setText("「%s」需要认证" % clean_name)
        self._body_lbl.setText(clean_msg)
        self.setAccessibleName("%s 需要认证：%s" % (clean_name, clean_msg))
        self.setVisible(True)
        get_announcer().announce(
            self,
            "%s 需要认证：%s" % (clean_name, clean_msg),
            urgency="assertive",
        )

    def hide_banner(self, *, fallback_targets: Sequence[QWidget | None] = ()) -> None:
        if not self._state_key[0]:
            return
        prev_name = self._state_key[1]
        self._state_key = (False, "", "")
        self._hide_preserving_focus(fallback_targets)
        get_announcer().announce(
            self,
            "频道「%s」认证提示已关闭" % prev_name if prev_name else "频道认证提示已关闭",
            urgency="polite",
        )

    def message_text(self) -> str:
        return self._body_lbl.text()


class KickBanner(_InlineBannerBase):
    """当前频道被房主移出/账号撤销的内联提示横幅：展示原因并提供手动「重新连接」入口。"""

    reconnect_clicked = Signal()
    switch_account_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            role="kick-banner",
            accessible_name="会话已断开提示",
            badge_text="会话已结束",
            badge_tone="error",
            title="房主已结束你的会话",
            parent=parent,
        )
        self._state_key: tuple[bool, str, str, str] = (False, "", "", "")

        self.switch_btn = self._add_action_button(
            "切换账号",
            accessible_name="清除保存凭据并切换账号",
            on_click=self.switch_account_clicked.emit,
        )
        self.switch_btn.setVisible(False)
        self.reconnect_btn = self._add_action_button(
            "重新连接",
            accessible_name="手动重新连接当前频道",
            on_click=self.reconnect_clicked.emit,
            variant="primary",
        )

    def show_kicked(self, channel_name: str, reason: str, *, code: str = "") -> None:
        clean_name = channel_name.strip() or "当前频道"
        clean_code = code.strip()
        is_revoked = clean_code == "account_revoked"
        default_reason = "你的账号已被房主移除" if is_revoked else "你已被房主移出房间"
        clean_reason = reason.strip() or default_reason
        key = (True, clean_name, clean_code, clean_reason)
        if key == self._state_key:
            return
        self._state_key = key
        self._badge.setText("账号已撤销" if is_revoked else "会话已结束")
        title = (
            "「%s」账号访问权限已撤销" % clean_name
            if is_revoked
            else "「%s」连接已由房主断开" % clean_name
        )
        self._title_lbl.setText(title)
        self._body_lbl.setText(clean_reason)
        self.switch_btn.setVisible(is_revoked)
        summary = "%s：%s" % (title, clean_reason)
        self.setAccessibleName(summary)
        self.setVisible(True)
        get_announcer().announce(self, summary, urgency="assertive")

    def hide_banner(self, *, fallback_targets: Sequence[QWidget | None] = ()) -> None:
        if not self._state_key[0]:
            return
        prev_name = self._state_key[1]
        self._state_key = (False, "", "", "")
        self._hide_preserving_focus(fallback_targets)
        get_announcer().announce(
            self,
            "频道「%s」断开提示已关闭" % prev_name if prev_name else "会话断开提示已关闭",
            urgency="polite",
        )

    def message_text(self) -> str:
        return self._body_lbl.text()


class TlsTrustBanner(_InlineBannerBase):
    """当前频道内联 TLS 证书信任与指纹变更恢复横幅：暂停自动重连并引导核对指纹。"""

    verify_clicked = Signal()
    update_pin_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            role="tls-banner",
            accessible_name="主机 TLS 证书信任提示",
            badge_text="证书未信任",
            badge_tone="busy",
            title="主机 TLS 证书需要确认",
            parent=parent,
        )
        self.setProperty("tone", "error")
        self._state_key: tuple[bool, str, str, str, bool] = (False, "", "", "", False)
        self._is_pin_mismatch = False

        self.action_btn = self._add_action_button(
            "重新验证指纹",
            accessible_name="重新验证主机 TLS 证书指纹",
            on_click=self._on_action_clicked,
            variant="primary",
        )

    def _on_action_clicked(self) -> None:
        if self._is_pin_mismatch:
            self.update_pin_clicked.emit()
        else:
            self.verify_clicked.emit()

    def show_tls_blocked(
        self,
        channel_name: str,
        reason: str,
        detail: str = "",
        *,
        has_peer_fp: bool = False,
    ) -> None:
        clean_name = channel_name.strip() or "当前频道"
        clean_reason = reason.strip() or "pin_mismatch"
        clean_detail = detail.strip()
        can_compare = clean_reason == "pin_mismatch" and bool(has_peer_fp)
        key = (True, clean_name, clean_reason, clean_detail, can_compare)
        if key == self._state_key:
            return
        self._state_key = key
        self._is_pin_mismatch = can_compare

        if clean_reason == "pin_mismatch":
            badge_text = "证书已变更"
            badge_tone = "busy"
            banner_tone = "error"
            title = "「%s」主机 TLS 证书已变更" % clean_name
            body = "连接已暂停。请与房主核对新的 SHA-256 指纹后再更新信任。"
            btn_text = "核对并更新证书" if can_compare else "重新验证指纹"
            btn_a11y = (
                "核对新旧 SHA-256 指纹并更新固定证书"
                if can_compare
                else "清除旧指纹并重新验证主机证书"
            )
        elif clean_reason == "tofu_rejected":
            badge_text = "证书未信任"
            badge_tone = "busy"
            banner_tone = "busy"
            title = "「%s」主机 TLS 证书未信任" % clean_name
            body = "连接已暂停，不再自动重连。与房主核对 SHA-256 指纹后，可点击右侧按钮重新验证。"
            btn_text = "重新验证指纹"
            btn_a11y = "重新验证主机 TLS 证书指纹"
        elif clean_reason == "invalid_pin":
            badge_text = "固定指纹无效"
            badge_tone = "error"
            banner_tone = "error"
            title = "「%s」本地固定证书指纹无效" % clean_name
            body = (
                clean_detail or "本地保存的 SHA-256 指纹格式无效，连接已暂停。请重新验证主机指纹。"
            )
            btn_text = "重新验证指纹"
            btn_a11y = "清除无效指纹并重新验证主机证书"
        else:
            badge_text = "证书校验失败"
            badge_tone = "error"
            banner_tone = "error"
            title = "「%s」主机 TLS 证书校验失败" % clean_name
            body = clean_detail or "连接已暂停。请确认主机证书状态后重新验证。"
            btn_text = "重新验证指纹"
            btn_a11y = "重新验证主机 TLS 证书指纹"

        if self.property("tone") != banner_tone:
            self.setProperty("tone", banner_tone)
            self.style().unpolish(self)
            self.style().polish(self)
        self._badge.setText(badge_text)
        self._badge.set_tone(badge_tone)
        self._title_lbl.setText(title)
        self._body_lbl.setText(body)
        self.action_btn.setText(btn_text)
        self.action_btn.setAccessibleName(btn_a11y)
        summary = "%s（%s）：%s" % (title, badge_text, body)
        self.setAccessibleName(summary)
        self.setVisible(True)
        get_announcer().announce(self, summary, urgency="assertive")

    def hide_banner(self, *, fallback_targets: Sequence[QWidget | None] = ()) -> None:
        if not self._state_key[0]:
            return
        prev_name = self._state_key[1]
        self._state_key = (False, "", "", "", False)
        self._is_pin_mismatch = False
        self._hide_preserving_focus(fallback_targets)
        get_announcer().announce(
            self,
            "频道「%s」证书提示已关闭" % prev_name if prev_name else "主机证书提示已关闭",
            urgency="polite",
        )

    def badge_text(self) -> str:
        return self._badge.text()

    def message_text(self) -> str:
        return self._body_lbl.text()


class ReconnectBanner(_InlineBannerBase):
    """当前频道内联断线重连横幅：展示具体断线原因、下次自动重连倒计时与「立即重连」按钮。"""

    reconnect_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            role="warning-banner",
            accessible_name="频道重连提示",
            badge_text="连接断开",
            badge_tone="busy",
            title="频道连接已断开",
            parent=parent,
        )
        self._announced_key: tuple[bool, str, str] = (False, "", "")
        self._render_key: tuple[bool, str, str, int] = (False, "", "", -1)

        self.reconnect_btn = self._add_action_button(
            "立即重连",
            accessible_name="立即重连当前频道",
            on_click=self.reconnect_clicked.emit,
            variant="primary",
        )

    def show_disconnect(
        self,
        channel_name: str,
        reason: str,
        remaining_s: int = 0,
    ) -> None:
        clean_name = channel_name.strip() or "当前频道"
        clean_reason = reason.strip() or "网络连接已断开"
        secs = max(0, int(remaining_s))
        render_key = (True, clean_name, clean_reason, secs)
        if render_key == self._render_key:
            return
        self._render_key = render_key

        self._title_lbl.setText("「%s」连接已断开" % clean_name)
        countdown = "%d 秒后自动重连" % secs if secs > 0 else "即将自动重连"
        self._body_lbl.setText("%s · %s" % (clean_reason, countdown))
        self.setAccessibleName("%s 连接已断开：%s" % (clean_name, clean_reason))
        self.setVisible(True)

        # 仅在断线原因或频道变更时向读屏播报，避免每 500ms 倒计时刷新重复打扰。
        announce_key = (True, clean_name, clean_reason)
        if announce_key != self._announced_key:
            self._announced_key = announce_key
            get_announcer().announce(
                self,
                "%s 连接已断开：%s" % (clean_name, clean_reason),
                urgency="polite",
            )

    def hide_banner(self, *, fallback_targets: Sequence[QWidget | None] = ()) -> None:
        if not self._render_key[0]:
            return
        prev_name = self._announced_key[1]
        self._announced_key = (False, "", "")
        self._render_key = (False, "", "", -1)
        self._hide_preserving_focus(fallback_targets)
        get_announcer().announce(
            self,
            "频道「%s」重连提示已关闭" % prev_name if prev_name else "频道重连提示已关闭",
            urgency="polite",
        )

    def message_text(self) -> str:
        return self._body_lbl.text()


class HotkeyConflictBanner(_InlineBannerBase):
    """全局热键冲突常驻内联提示条：不被状态栏后续消息覆盖，并引导用户使用系统托盘。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            role="warning-banner",
            accessible_name="全局热键冲突提示",
            badge_text="热键冲突",
            badge_tone="busy",
            title="部分全局热键注册失败",
            parent=parent,
        )
        self._failed: list[str] = []

    def set_conflicts(self, failed: list[str]) -> None:
        cleaned = [item.strip() for item in failed if item and item.strip()]
        if cleaned == self._failed:
            return
        self._failed = cleaned
        if not cleaned:
            self._body_lbl.setText("")
            self.setAccessibleName("全局热键冲突提示")
            self._hide_preserving_focus()
            get_announcer().announce(self, "全局热键冲突提示已关闭", urgency="polite")
            return
        joined = "、".join(cleaned)
        msg = (
            "热键 %s 已被其他软件占用；可通过系统托盘图标显隐控制面板、切换鼠标穿透或退出。"
            % joined
        )
        self._body_lbl.setText(msg)
        self.setAccessibleName("部分全局热键注册失败：%s" % msg)
        self.setVisible(True)
        get_announcer().announce(self, "部分全局热键注册失败：%s" % msg, urgency="polite")

    def failed_hotkeys(self) -> list[str]:
        return list(self._failed)

    def message_text(self) -> str:
        return self._body_lbl.text()


class EmptyStateCard(QFrame):
    """无频道时的首屏引导卡：一眼看懂怎么粘贴邀请码或输入地址加入房间。"""

    def __init__(
        self,
        title: str,
        description: str,
        cta_text: str,
        on_cta: Callable[[], None],
        secondary_text: str = "",
        on_secondary: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "empty-card")
        self.setMinimumWidth(300)
        self.setMaximumWidth(540)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.SP_XL, T.SP_XL, T.SP_XL, T.SP_XL)
        lay.setSpacing(T.SP_M)

        badge = PillBadge("快速开黑同屏", tone="accent", parent=self)
        lay.addWidget(badge, alignment=Qt.AlignmentFlag.AlignHCenter)

        t = plain_label(title, self, role="display")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(t)

        desc = plain_label(description, self, role="muted", word_wrap=True)
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setMinimumHeight(42)
        lay.addWidget(desc)

        lay.addSpacing(4)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(T.SP_M)
        btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cta = QPushButton(cta_text, self)
        cta.setProperty("variant", "primary")
        cta.setMinimumHeight(34)
        cta.setCursor(Qt.CursorShape.PointingHandCursor)
        cta.clicked.connect(on_cta)
        btn_row.addWidget(cta)
        self.cta_btn = cta

        self.secondary_btn: QPushButton | None = None
        if secondary_text and on_secondary is not None:
            sec = QPushButton(secondary_text, self)
            sec.setMinimumHeight(34)
            sec.setCursor(Qt.CursorShape.PointingHandCursor)
            sec.clicked.connect(on_secondary)
            btn_row.addWidget(sec)
            self.secondary_btn = sec
        lay.addLayout(btn_row)


class ClientMetricRow(QFrame):
    """共享端在线观看者遥测行。"""

    kick_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "row")
        self._member_id = ""
        self._target_label = ""
        self._kick_pending = False
        self._initialized = False
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(10)

        self._dot = StatusDot("online", size=7, parent=self)
        lay.addWidget(self._dot)

        self._name = plain_label("", self)
        self._name.setStyleSheet(
            f"color: {T.FG_PRIMARY}; font-weight: 600; background: transparent;"
        )
        self._name.setMinimumWidth(84)
        lay.addWidget(self._name)

        self._addr = plain_label("", self, role="mono")
        lay.addWidget(self._addr, 1)

        self._uptime = plain_label("", self, role="mono")
        lay.addWidget(self._uptime)

        self._rate = plain_label("", self, role="mono")
        self._rate.setMinimumWidth(78)
        self._rate.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self._rate)

        self._total = plain_label("", self, role="mono")
        self._total.setMinimumWidth(68)
        self._total.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self._total)

        self._badge = PillBadge("正常", tone="online", parent=self)
        lay.addWidget(self._badge)

        self.kick_btn = QPushButton("踢出", self)
        self.kick_btn.setProperty("variant", "danger")
        self.kick_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.kick_btn.setAccessibleName("踢出观看者")
        self.kick_btn.setVisible(False)
        self.kick_btn.clicked.connect(self._on_kick_clicked)
        lay.addWidget(self.kick_btn)

    @property
    def member_id(self) -> str:
        """返回该行绑定的观看者标识（兼容无标识的旧元组行返回空串）。"""
        return self._member_id

    def _on_kick_clicked(self) -> None:
        if self._member_id:
            self.kick_requested.emit(self._member_id)

    def _sync_row_accessible_name(
        self,
        name: str,
        addr: str,
        rate: str,
        quality: str,
        *,
        notify_a11y: bool,
    ) -> None:
        """同步观看者行整体的无障碍名称（含姓名、地址、码率与连接质量）。"""
        parts = [p for p in (name.strip(), addr.strip(), rate.strip(), quality.strip()) if p]
        row_acc = "，".join(parts)
        if row_acc != self.accessibleName():
            self.setAccessibleName(row_acc)
            if notify_a11y:
                get_announcer().notify_name_changed(self)

    def _sync_kick_button(self, *, kick_pending: bool, notify_a11y: bool) -> None:
        """同步踢出按钮文案、启用态与无障碍名称，并在变更后通知辅助技术。"""
        self._kick_pending = bool(kick_pending)
        has_target = bool(self._member_id)
        self.kick_btn.setVisible(has_target)
        self.kick_btn.setEnabled(has_target and not self._kick_pending)
        btn_text = "踢出中…" if self._kick_pending else "踢出"
        if self.kick_btn.text() != btn_text:
            self.kick_btn.setText(btn_text)
        target_label = self._target_label or self._member_id
        if target_label:
            acc_name = (
                "正在踢出观看者 %s" % target_label
                if self._kick_pending
                else "踢出观看者 %s" % target_label
            )
        else:
            acc_name = "正在踢出观看者" if self._kick_pending else "踢出观看者"
        if acc_name != self.kick_btn.accessibleName():
            self.kick_btn.setAccessibleName(acc_name)
            if notify_a11y and has_target:
                get_announcer().notify_name_changed(self.kick_btn)

    def set_kick_pending(self, pending: bool) -> None:
        """原地切换踢出中状态并同步踢出按钮的无障碍名称与辅助技术通知。"""
        self._sync_kick_button(kick_pending=bool(pending), notify_a11y=True)

    def update_data(
        self,
        name: str,
        addr: str,
        uptime: str,
        rate: str,
        total: str,
        quality: str,
        quality_ok: bool = True,
        *,
        tone: str | None = None,
        tooltip: str = "",
        member_id: str = "",
        kick_pending: bool = False,
    ) -> None:
        self._name.setText(name)
        self._addr.setText(addr)
        self._uptime.setText(uptime)
        self._rate.setText(rate)
        self._total.setText(total)
        self._badge.setText(quality)
        resolved_tone = (
            tone
            if tone in ("online", "busy", "error", "neutral")
            else ("online" if quality_ok else "busy")
        )
        dot_state = {"online": "online", "busy": "busy", "error": "error"}.get(
            resolved_tone, "offline"
        )
        self._dot.set_state(dot_state)
        self._badge.set_tone(resolved_tone)
        safe_tip = plain_tooltip(tooltip)
        self.setToolTip(safe_tip)
        self._badge.setToolTip(safe_tip)
        clean_id = member_id.strip() if isinstance(member_id, str) else ""
        self._member_id = clean_id
        self._target_label = name or addr or clean_id
        notify_a11y = self._initialized
        self._sync_row_accessible_name(name, addr, rate, quality, notify_a11y=notify_a11y)
        self._sync_kick_button(kick_pending=kick_pending, notify_a11y=notify_a11y)
        if self._target_label:
            self.kick_btn.setToolTip(plain_tooltip("断开 %s 的连接" % self._target_label))
        self._initialized = True


class VideoCanvas(QWidget):
    """高性能自绘视频画布：复用自有 QImage 缓冲 + 直接 QPainter 缩放，零每帧 QPixmap 分配。

    正确性保障：
    1. 始终使用自有 `QImage(w, h, Format_BGR888)`，杜绝 PySide6 裸指针悬空崩溃；
    2. 按 `bytesPerLine()` 逐行写入（w*3 非 4 字节对齐如 854x480 时不错位、不越界）；
    3. 对非 C 连续的 PyAV 视图自动 `np.ascontiguousarray`；
    4. 帧尺寸未变时原地复用 `self._image`，60fps 零堆分配抖动。
    """

    double_clicked = Signal()

    def __init__(
        self,
        placeholder: str = "",
        *,
        keep_aspect: bool = False,
        rounded: bool = False,
        accessible_name: str = "实时视频画面",
        announcer: AccessibilityAnnouncer | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._img_shape: tuple[int, int] = (0, 0)
        self._placeholder = placeholder
        self._keep_aspect = keep_aspect
        self._rounded = rounded
        self._accessible_name = accessible_name.strip() or "实时视频画面"
        self._announcer = announcer if announcer is not None else get_announcer()
        self.has_frame = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, not rounded)
        self.setAccessibleName(self._accessible_name)
        self.setAccessibleDescription(placeholder.strip() or "等待画面")

    def _sync_live_accessibility(self, w: int, h: int, *, was_live: bool) -> None:
        """仅在由占位切入实时画面或分辨率变化时同步无障碍描述，避免 60fps 稳态分配。"""
        desc = "实时画面 %dx%d" % (w, h)
        self.setAccessibleDescription(desc)
        if not was_live:
            self._announcer.announce(self, desc, urgency="polite")

    def set_frame(self, frame_bgr: FrameBGR) -> bool:
        """将 (h, w, 3) uint8 BGR 帧安全写入复用 QImage 并触发重绘。"""
        if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3:
            return False
        h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        if w <= 0 or h <= 0:
            return False

        was_live = self.has_frame
        shape_changed = self._img_shape != (w, h)
        if self._image is None or shape_changed:
            img = QImage(w, h, QImage.Format.Format_BGR888)
            if img.isNull():
                return False
            self._image = img
            self._img_shape = (w, h)
        else:
            img = self._image

        bpl = int(img.bytesPerLine())
        row_bytes = w * 3
        contig = frame_bgr if frame_bgr.flags.c_contiguous else np.ascontiguousarray(frame_bgr)
        plane = contig.reshape(h, row_bytes)
        dst = np.frombuffer(img.bits(), dtype=np.uint8)
        if bpl == row_bytes:
            dst[: row_bytes * h] = plane.reshape(-1)
        else:
            dst.reshape(h, bpl)[:, :row_bytes] = plane
        del dst, plane

        self.has_frame = True
        if not was_live or shape_changed:
            self._sync_live_accessibility(w, h, was_live=was_live)
        self.update()
        return True

    def set_image(self, image: QImage) -> bool:
        """直接复用已有 QImage 引用并触发重绘（零像素字节拷贝）。"""
        if image.isNull() or image.width() <= 0 or image.height() <= 0:
            return False
        w, h = image.width(), image.height()
        was_live = self.has_frame
        shape_changed = self._img_shape != (w, h)
        self._image = image
        self._img_shape = (w, h)
        self.has_frame = True
        if not was_live or shape_changed:
            self._sync_live_accessibility(w, h, was_live=was_live)
        self.update()
        return True

    def set_placeholder(self, text: str) -> None:
        """清空视频帧并显示居中提示文字，同时同步无障碍描述并温和播报状态变化。"""
        changed = self.has_frame or text != self._placeholder
        self.has_frame = False
        self._placeholder = text
        if changed:
            desc = text.strip() or "等待画面"
            self.setAccessibleDescription(desc)
            self._announcer.announce(self, desc, urgency="polite")
            self.update()

    def current_image(self) -> QImage | None:
        """返回当前复用缓冲中的 QImage（无画面时返回 None，便于单测像素校验）。"""
        return self._image if self.has_frame else None

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        rect = self.rect()

        if self.has_frame and self._image is not None and not self._image.isNull():
            if self._keep_aspect:
                p.fillRect(rect, QColor(T.BG_DEEP))
                iw, ih = self._image.width(), self._image.height()
                if iw > 0 and ih > 0 and rect.width() > 0 and rect.height() > 0:
                    scale = min(rect.width() / float(iw), rect.height() / float(ih))
                    dw = max(1, int(round(iw * scale)))
                    dh = max(1, int(round(ih * scale)))
                    dx = (rect.width() - dw) // 2
                    dy = (rect.height() - dh) // 2
                    target = QRect(dx, dy, dw, dh)
                else:
                    target = rect
            else:
                target = rect
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            p.drawImage(target, self._image)
        else:
            p.fillRect(rect, QColor(T.BG_DEEP))
            p.setPen(QColor(T.FG_SECONDARY))
            p.drawText(
                rect.adjusted(12, 8, -12, -8),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._placeholder,
            )

        if self._rounded:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(QPen(QColor(T.BORDER_SUBTLE), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(rect.adjusted(0, 0, -1, -1), T.RADIUS_SM, T.RADIUS_SM)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


_HOTKEY_MODIFIER_KEYS: frozenset[int] = frozenset(
    {
        int(Qt.Key.Key_Control),
        int(Qt.Key.Key_Shift),
        int(Qt.Key.Key_Alt),
        int(Qt.Key.Key_AltGr),
        int(Qt.Key.Key_Meta),
        int(Qt.Key.Key_Super_L),
        int(Qt.Key.Key_Super_R),
        int(Qt.Key.Key_Hyper_L),
        int(Qt.Key.Key_Hyper_R),
    }
)

_QT_KEY_TO_TOKEN: dict[int, str] = {
    int(Qt.Key.Key_Left): "Left",
    int(Qt.Key.Key_Up): "Up",
    int(Qt.Key.Key_Right): "Right",
    int(Qt.Key.Key_Down): "Down",
    int(Qt.Key.Key_Home): "Home",
    int(Qt.Key.Key_End): "End",
    int(Qt.Key.Key_PageUp): "PgUp",
    int(Qt.Key.Key_PageDown): "PgDn",
    int(Qt.Key.Key_Insert): "Ins",
    int(Qt.Key.Key_Delete): "Del",
    int(Qt.Key.Key_Space): "Space",
    int(Qt.Key.Key_Tab): "Tab",
    int(Qt.Key.Key_Backtab): "Tab",
    int(Qt.Key.Key_Escape): "Esc",
    int(Qt.Key.Key_QuoteLeft): "`",
    int(Qt.Key.Key_AsciiTilde): "`",
    int(Qt.Key.Key_Minus): "-",
    int(Qt.Key.Key_Underscore): "-",
    int(Qt.Key.Key_Equal): "=",
    int(Qt.Key.Key_Plus): "=",
    int(Qt.Key.Key_BracketLeft): "[",
    int(Qt.Key.Key_BraceLeft): "[",
    int(Qt.Key.Key_BracketRight): "]",
    int(Qt.Key.Key_BraceRight): "]",
    # Shift+数字键在部分键盘布局下会映射为符号键码，归回主数字键以保证组合键可录制
    int(Qt.Key.Key_Exclam): "1",
    int(Qt.Key.Key_At): "2",
    int(Qt.Key.Key_NumberSign): "3",
    int(Qt.Key.Key_Dollar): "4",
    int(Qt.Key.Key_Percent): "5",
    int(Qt.Key.Key_AsciiCircum): "6",
    int(Qt.Key.Key_Ampersand): "7",
    int(Qt.Key.Key_Asterisk): "8",
    int(Qt.Key.Key_ParenLeft): "9",
    int(Qt.Key.Key_ParenRight): "0",
}


def _qt_key_to_token(key: int) -> str | None:
    """将 Qt 按键枚举映射为 parse_hotkey_string 可识别的主键名称；不支持时返回 None。"""
    if int(Qt.Key.Key_A) <= key <= int(Qt.Key.Key_Z):
        return chr(ord("A") + (key - int(Qt.Key.Key_A)))
    if int(Qt.Key.Key_0) <= key <= int(Qt.Key.Key_9):
        return chr(ord("0") + (key - int(Qt.Key.Key_0)))
    if int(Qt.Key.Key_F1) <= key <= int(Qt.Key.Key_F12):
        return "F%d" % (key - int(Qt.Key.Key_F1) + 1)
    return _QT_KEY_TO_TOKEN.get(key)


class HotkeyCaptureEdit(QLineEdit):
    """点击或键盘激活后直接录制全局快捷键的只读输入框。

    支持：
    - 点击或聚焦后按 Enter/Space 进入录制态；
    - 录制态下按 Esc 取消并恢复原热键；
    - 按 Backspace/Delete（无修饰键）清除绑定并发出空字符串；
    - 仅按修饰键或不受支持按键时保持录制态且不发出损坏绑定；
    - 通过动态属性 ``recording`` 与 ``conflict`` 驱动主题高亮样式。
    """

    hotkey_recorded = Signal(str)
    recording_changed = Signal(bool)
    invalid_input = Signal(str)

    _RECORDING_PROMPT = "请按下快捷键…"
    _UNBOUND_PLACEHOLDER = "未绑定（点击录制）"

    def __init__(self, initial_hotkey: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hotkey: str = (initial_hotkey or "").strip()
        self._recording: bool = False
        self._conflict: bool = False

        self.setReadOnly(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setPlaceholderText(self._UNBOUND_PLACEHOLDER)
        self.setProperty("recording", False)
        self.setProperty("conflict", False)
        self.setText(self._hotkey)

    def _repolish(self) -> None:
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()

    def hotkey(self) -> str:
        return self._hotkey

    def set_hotkey(self, text: str) -> None:
        """同步外部热键文本（不触发 hotkey_recorded 信号）。"""
        self._hotkey = (text or "").strip()
        if not self._recording:
            self.setText(self._hotkey)

    def is_recording(self) -> bool:
        return self._recording

    def set_conflict(self, conflict: bool) -> None:
        """切换热键冲突高亮动态属性。"""
        val = bool(conflict)
        if self._conflict == val:
            return
        self._conflict = val
        self.setProperty("conflict", val)
        self._repolish()

    def start_recording(self) -> None:
        """进入快捷键录制态，暂停全局热键钩子并提示用户按键。"""
        if self._recording:
            return
        self._recording = True
        self.setProperty("recording", True)
        self.setText(self._RECORDING_PROMPT)
        self._repolish()
        self.recording_changed.emit(True)

    def cancel_recording(self) -> None:
        """退出录制态并恢复先前已绑定的快捷键文案。"""
        if not self._recording:
            return
        self._recording = False
        self.setProperty("recording", False)
        self.setText(self._hotkey)
        self._repolish()
        self.recording_changed.emit(False)

    def clear_hotkey(self) -> None:
        """清除当前热键绑定；若处于录制态则先提交空绑定再退出录制态。"""
        was_recording = self._recording
        changed = bool(self._hotkey)
        self._hotkey = ""
        if was_recording:
            self._recording = False
            self.setProperty("recording", False)
        self.setText("")
        if was_recording:
            self._repolish()
        if changed or was_recording:
            self.hotkey_recorded.emit("")
        if was_recording:
            self.recording_changed.emit(False)

    @staticmethod
    def _extract_modifier_names(mods: Qt.KeyboardModifier) -> list[str]:
        names: list[str] = []
        if mods & Qt.KeyboardModifier.ControlModifier:
            names.append("Ctrl")
        if mods & Qt.KeyboardModifier.AltModifier:
            names.append("Alt")
        if mods & Qt.KeyboardModifier.ShiftModifier:
            names.append("Shift")
        if mods & Qt.KeyboardModifier.MetaModifier:
            names.append("Win")
        return names

    def event(self, event: QEvent) -> bool:
        # 录制态下允许带 Ctrl/Alt/Win 的 Tab 组合被捕获；无修饰键 Tab 保持 Qt 焦点切换
        if (
            self._recording
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
        ):
            if event.key() in (int(Qt.Key.Key_Tab), int(Qt.Key.Key_Backtab)):
                mods = event.modifiers()
                if mods & (
                    Qt.KeyboardModifier.ControlModifier
                    | Qt.KeyboardModifier.AltModifier
                    | Qt.KeyboardModifier.MetaModifier
                ):
                    self.keyPressEvent(event)
                    return True
        return super().event(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self.start_recording()
            event.accept()
            return
        super().mousePressEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        if self._recording:
            self.cancel_recording()
        super().focusOutEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = int(event.key())
        mod_names = self._extract_modifier_names(event.modifiers())

        if not self._recording:
            if not mod_names and key in (
                int(Qt.Key.Key_Return),
                int(Qt.Key.Key_Enter),
                int(Qt.Key.Key_Space),
            ):
                self.start_recording()
                event.accept()
                return
            if not mod_names and key in (int(Qt.Key.Key_Backspace), int(Qt.Key.Key_Delete)):
                if self._hotkey:
                    self.clear_hotkey()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        if event.isAutoRepeat():
            event.accept()
            return

        # 录制态下无修饰键 Esc -> 取消录制并恢复原值
        if not mod_names and key == int(Qt.Key.Key_Escape):
            self.cancel_recording()
            event.accept()
            return

        # 录制态下无修饰键 Backspace / Delete -> 清除绑定
        if not mod_names and key in (int(Qt.Key.Key_Backspace), int(Qt.Key.Key_Delete)):
            self.clear_hotkey()
            event.accept()
            return

        # 仅按下修饰键时保持录制态并实时预览当前修饰键
        if key in _HOTKEY_MODIFIER_KEYS:
            if mod_names:
                self.setText("+".join(mod_names) + "+…")
            event.accept()
            return

        token = _qt_key_to_token(key)
        if token is None:
            self.invalid_input.emit("不支持该按键，请使用字母、数字、方向键或 F1-F12")
            event.accept()
            return

        if not mod_names:
            self.invalid_input.emit("快捷键必须包含至少一个修饰键（Ctrl/Alt/Shift/Win）")
            event.accept()
            return

        raw_combo = "+".join([*mod_names, token])
        try:
            _mods, _vk, canonical = parse_hotkey_string(raw_combo)
        except ValueError as exc:
            self.invalid_input.emit(str(exc))
            event.accept()
            return

        self._recording = False
        self._hotkey = canonical
        self.setProperty("recording", False)
        self.setText(canonical)
        self._repolish()
        # 先发出录制结果再发出录制结束，便于宿主合并热键重载
        self.hotkey_recorded.emit(canonical)
        self.recording_changed.emit(False)
        event.accept()


class HotkeyInputRow(QWidget):
    """共享全局热键输入行：可见伙伴标签 + 标准 QLineEdit + 未保存提示 + 应用/还原按钮 + 冲突徽章。

    无障碍与交互约定：
    - 保留标准 `QLineEdit` 文本输入，避免键盘陷阱（WCAG 2.2 SC 2.1.2）并兼容读屏、听写与粘贴；
    - 仅在 `returnPressed` 或显式点击「应用」时触发提交，失焦/Tab 绝不覆盖输入或抢占焦点；
    - 支持行内「还原」按钮及输入框内按 `Esc` 撤销未保存修改并清除行错误态；
    - `accessibleDescription` 由三层动态合成：基础用法提示 + 实时系统热键冲突态 + 当前校验错误文本。
    """

    sig_apply_requested = Signal(str, str)
    sig_reverted = Signal(str)

    def __init__(
        self,
        action: str,
        action_title: str,
        initial_hotkey: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "transparent")
        self.action = action
        self.action_title = action_title
        self._saved_value = (initial_hotkey or "").strip()
        self._base_description = (
            "全局热键：%s；输入组合键（如 Ctrl+Alt+X）后按回车或点应用保存，按 Esc 还原，留空并应用可清除"
            % action_title
        )
        self._conflict_text = ""
        self._error_text = ""
        self._has_conflict = False
        self._dirty = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.edit = QLineEdit(self._saved_value, self)
        self.edit.setMinimumWidth(120)
        self.edit.setPlaceholderText("未绑定（例如 Ctrl+Alt+X）")
        self.edit.setProperty("conflict", False)
        self.edit.returnPressed.connect(self._on_submit)
        self.edit.textChanged.connect(self._on_text_changed)
        self.edit.installEventFilter(self)

        self.label = bind_accessible_label(
            action_title,
            self.edit,
            description=self._base_description,
            parent=self,
        )
        self.label.setMinimumWidth(92)

        self.unsaved_badge = PillBadge("未保存", tone="busy", show_tone_marker=True, parent=self)
        self.unsaved_badge.setVisible(False)

        self.apply_btn = QPushButton("应用", self)
        self.apply_btn.setProperty("variant", "pill")
        self.apply_btn.setAutoDefault(True)
        self.apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_btn.setAccessibleName("应用%s热键" % action_title)
        self.apply_btn.setToolTip("应用「%s」热键修改" % action_title)
        self.apply_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._on_submit)

        self.revert_btn = QPushButton("还原", self)
        self.revert_btn.setProperty("variant", "ghost")
        self.revert_btn.setAutoDefault(True)
        self.revert_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.revert_btn.setAccessibleName("还原%s热键" % action_title)
        self.revert_btn.setToolTip("还原「%s」为已保存热键（Esc）" % action_title)
        self.revert_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.revert_btn.setEnabled(False)
        self.revert_btn.clicked.connect(self.revert)

        self.conflict_badge = PillBadge("冲突", tone="error", show_tone_marker=True, parent=self)
        self.conflict_badge.setVisible(False)

        lay.addWidget(self.label)
        lay.addWidget(self.edit, 1)
        lay.addWidget(self.unsaved_badge)
        lay.addWidget(self.apply_btn)
        lay.addWidget(self.revert_btn)
        lay.addWidget(self.conflict_badge)

    def _repolish_edit(self) -> None:
        style = self.edit.style()
        if style is not None:
            style.unpolish(self.edit)
            style.polish(self.edit)
        self.edit.update()

    def _compose_accessible_description(self) -> str:
        parts = [self._base_description]
        if self._conflict_text:
            parts.append(self._conflict_text)
        if self._error_text:
            parts.append(self._error_text)
        return "；".join(parts)

    def _sync_accessible_description(self, *, notify: bool = False) -> None:
        desc = self._compose_accessible_description()
        changed = desc != self.edit.accessibleDescription()
        if changed:
            self.edit.setAccessibleDescription(desc)
        if notify and changed:
            get_announcer().announce(self.edit, desc, urgency="polite")

    def _sync_action_controls(self) -> None:
        self.unsaved_badge.setVisible(self._dirty)
        can_act = self._dirty or bool(self._error_text)
        win = self.window()
        focused = win.focusWidget() if win is not None else None
        had_action_focus = (
            self.apply_btn.hasFocus()
            or self.revert_btn.hasFocus()
            or focused is self.apply_btn
            or focused is self.revert_btn
        )
        if not can_act and had_action_focus and self.edit.isEnabled() and self.edit.isVisible():
            # 在禁用当前持有焦点的操作按钮前将焦点迁回输入框，避免焦点丢失（WCAG 2.2 SC 2.4.3 / 2.4.7）
            self.edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.apply_btn.setEnabled(can_act)
        self.revert_btn.setEnabled(can_act)

    def _on_text_changed(self, _text: str) -> None:
        self._dirty = self.edit.text().strip() != self._saved_value
        self._sync_action_controls()

    def _on_submit(self) -> None:
        self.sig_apply_requested.emit(self.action, self.edit.text())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.edit
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
        ):
            if (
                event.key() == int(Qt.Key.Key_Escape)
                and event.modifiers() == Qt.KeyboardModifier.NoModifier
            ):
                if self._dirty or self._error_text:
                    self.revert()
                    return True
        return super().eventFilter(watched, event)

    def saved_value(self) -> str:
        return self._saved_value

    def is_dirty(self) -> bool:
        return self._dirty

    def has_conflict(self) -> bool:
        return self._has_conflict

    def validation_error(self) -> str:
        return self._error_text

    def set_saved_value(self, value: str) -> None:
        """同步外部已保存热键并清除未保存/错误态（不触发提交信号）。"""
        self._saved_value = (value or "").strip()
        self.edit.blockSignals(True)
        self.edit.setText(self._saved_value)
        self.edit.blockSignals(False)
        self._dirty = False
        self._error_text = ""
        self._sync_action_controls()
        self._sync_accessible_description(notify=False)

    def update_saved_reference(self, value: str) -> None:
        """仅更新底层已保存参照值，保留用户当前未保存草稿。"""
        self._saved_value = (value or "").strip()
        self._dirty = self.edit.text().strip() != self._saved_value
        self._sync_action_controls()

    def set_conflict(
        self,
        has_conflict: bool,
        *,
        hotkey_label: str = "",
        notify: bool = True,
    ) -> None:
        """同步系统热键冲突徽章、输入框冲突态属性与三层无障碍描述。"""
        val = bool(has_conflict)
        label = (hotkey_label or self._saved_value).strip()
        new_conflict_text = (
            "系统热键冲突：当前快捷键 %s 已被其他软件占用，请修改后应用" % label
            if val and label
            else ("系统热键冲突：当前快捷键已被其他软件占用，请修改后应用" if val else "")
        )
        prop_changed = val != self._has_conflict
        self._has_conflict = val
        self._conflict_text = new_conflict_text
        self.conflict_badge.setVisible(val)
        if prop_changed:
            self.edit.setProperty("conflict", val)
            self._repolish_edit()
        self._sync_accessible_description(notify=notify)

    def set_validation_error(self, error_text: str) -> None:
        """更新行内校验错误层描述（播报由共享 ValidationBanner 统一负责，避免重复朗读）。"""
        self._error_text = (error_text or "").strip()
        self._sync_action_controls()
        self._sync_accessible_description(notify=False)

    def revert(self) -> None:
        """恢复为最近一次已保存绑定并清除行错误态，通知宿主清理关联校验横幅。"""
        self.edit.blockSignals(True)
        self.edit.setText(self._saved_value)
        self.edit.blockSignals(False)
        self._dirty = False
        self._error_text = ""
        self._sync_action_controls()
        self._sync_accessible_description(notify=False)
        self.sig_reverted.emit(self.action)
