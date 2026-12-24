# -*- coding: utf-8 -*-
"""可复用高级 UI 组件：状态圆点、语义徽章、自绘零分配 VideoCanvas 与 KOOK 风格列表行。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np
from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyleOption,
    QVBoxLayout,
    QWidget,
)

from cooppeek.media.capture import FrameBGR
from cooppeek.ui import tokens as T

_STATUS_COLOR: dict[str, str] = {
    "online": T.STATUS_ONLINE,
    "ok": T.STATUS_ONLINE,
    "receiving": T.STATUS_ONLINE,
    "busy": T.STATUS_BUSY,
    "connecting": T.STATUS_BUSY,
    "warn": T.STATUS_BUSY,
    "error": T.STATUS_ERROR,
    "offline": T.STATUS_OFFLINE,
    "disconnected": T.STATUS_OFFLINE,
}

_PILL_STYLE: dict[str, tuple[str, str]] = {
    "neutral": (T.TONE_NEUTRAL_BG, T.FG_SECONDARY),
    "accent": (T.ACCENT_MUTED, T.ACCENT_TEXT),
    "online": (T.TONE_ONLINE_BG, T.STATUS_ONLINE),
    "busy": (T.TONE_BUSY_BG, T.STATUS_BUSY),
    "error": (T.TONE_ERROR_BG, T.STATUS_ERROR),
}

_CHANNEL_STATUS_TEXT: dict[str, str] = {
    "online": "在线",
    "ok": "在线",
    "receiving": "在线接收中",
    "busy": "连接中",
    "connecting": "正在连接",
    "warn": "连接波动",
    "error": "连接异常",
    "offline": "离线",
    "disconnected": "已断开",
}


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
    label = QLabel(label_text, parent if parent is not None else widget.parentWidget())
    if role:
        label.setProperty("role", role)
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
        self.setToolTip(tooltip or name)
        if variant:
            self.setProperty("variant", variant)
        if fixed_size is not None:
            self.setFixedSize(fixed_size[0], fixed_size[1])
        self.setCursor(Qt.CursorShape.PointingHandCursor)


class StatusDot(QWidget):
    """抗锯齿状态圆点，用于频道轨、成员在线态与服务指示。"""

    def __init__(self, state: str = "offline", size: int = T.STATUS_DOT, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color = QColor(_STATUS_COLOR.get(state, T.STATUS_OFFLINE))
        self._size = max(5, int(size))
        self.setFixedSize(self._size + 2, self._size + 2)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def set_state(self, state: str) -> None:
        col = QColor(_STATUS_COLOR.get(state, T.STATUS_OFFLINE))
        if col != self._color:
            self._color = col
            self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._color)
        offset = (self.width() - self._size) / 2.0
        p.drawEllipse(int(offset), int(offset), self._size, self._size)


class PillBadge(QLabel):
    """圆角紧凑状态徽章（编码/FPS/延迟/成员角色）。"""

    def __init__(self, text: str = "", tone: str = "neutral", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._tone = ""
        self.set_tone(tone)

    def set_tone(self, tone: str) -> None:
        if tone == self._tone:
            return
        self._tone = tone
        bg, fg = _PILL_STYLE.get(tone, _PILL_STYLE["neutral"])
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; "
            f"border-radius: {T.RADIUS_XS}px; padding: 2px 7px; "
            f"font-size: {T.FS_SMALL}px; font-weight: 600;"
        )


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
        self.title_label = QLabel(title, self)
        self.title_label.setProperty("role", "heading")
        title_box.addWidget(self.title_label)
        self.subtitle_label: QLabel | None = None
        if subtitle:
            sub = QLabel(subtitle, self)
            sub.setProperty("role", "hint")
            sub.setWordWrap(True)
            title_box.addWidget(sub)
            self.subtitle_label = sub
        self.header_row.addLayout(title_box, 1)
        self._root.addLayout(self.header_row)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(T.SP_S)
        self._root.addLayout(self.body)


class ChannelRailButton(QWidget):
    """左侧 KOOK/Discord 频道图标轨单槽（含左侧激活条与右下在线圆点）。"""

    clicked = Signal()

    def __init__(
        self,
        label: str,
        tooltip: str = "",
        status: str = "offline",
        active: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setFixedSize(T.ICON_RAIL_W - 2, 46)
        self.setToolTip(tooltip)

        self._label = label.strip() or "未命名频道"
        self._status = status
        self._active = active
        self._indicator = QFrame(self)
        self._indicator.setFixedSize(3, 24 if active else 0)
        self._indicator.move(0, 11)
        self._indicator.setStyleSheet(
            f"background-color: {T.ACCENT_TEXT}; border-radius: 2px;"
        )

        monogram = (label.strip()[:2] or "?").upper()
        self._btn = QPushButton(monogram, self)
        self._btn.setProperty("variant", "rail-icon")
        self._btn.setProperty("active", "true" if active else "false")
        self._btn.setFixedSize(38, 38)
        self._btn.move(10, 4)
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.setToolTip(tooltip)
        self._btn.clicked.connect(self.clicked.emit)

        self._dot = StatusDot(status, size=8, parent=self)
        self._dot.move(39, 32)
        self._dot.raise_()
        self._refresh_accessible_name()

    def _refresh_accessible_name(self) -> None:
        status_text = _CHANNEL_STATUS_TEXT.get(self._status, self._status or "未知状态")
        suffix = "（当前频道）" if self._active else ""
        acc_name = "%s · %s%s" % (self._label, status_text, suffix)
        self.setAccessibleName(acc_name)
        self._btn.setAccessibleName(acc_name)

    def set_state(self, status: str, active: bool, tooltip: str = "") -> None:
        self._status = status
        self._active = active
        self._indicator.setFixedHeight(24 if active else 0)
        self._btn.setProperty("active", "true" if active else "false")
        self._btn.style().unpolish(self._btn)
        self._btn.style().polish(self._btn)
        self._dot.set_state(status)
        if tooltip:
            self.setToolTip(tooltip)
            self._btn.setToolTip(tooltip)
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
        self.setCheckable(True)
        self.setChecked(bool(active))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setText(title)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.setProperty("role", "row")
        self.setProperty("selected", "true" if active else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(8)

        dot = StatusDot("online" if live else "offline", size=7, parent=self)
        dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(dot)

        text_col = QVBoxLayout()
        text_col.setSpacing(1)
        self._title_lbl = QLabel(title, self)
        self._title_lbl.setProperty("role", "accent" if active else "row-title")
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        d_lbl = QLabel(detail, self)
        d_lbl.setProperty("role", "hint")
        d_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_col.addWidget(self._title_lbl)
        text_col.addWidget(d_lbl)
        lay.addLayout(text_col, 1)

        if active:
            badge = PillBadge("当前", tone="accent", parent=self)
            badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            lay.addWidget(badge)

        self.clicked.connect(self._on_clicked)

    def _on_clicked(self) -> None:
        # 画面源为单选切换：激活后保持选中态并同步动态属性，供 QSS 与无障碍状态一致
        if not self.isChecked():
            self.setChecked(True)
        self.setProperty("selected", "true")
        self._title_lbl.setProperty("role", "accent")
        self.style().unpolish(self)
        self.style().polish(self)
        self._title_lbl.style().unpolish(self._title_lbl)
        self._title_lbl.style().polish(self._title_lbl)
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
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.member_id = member_id
        self.setProperty("role", "row")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 6, 8, 6)
        lay.setSpacing(8)

        dot = StatusDot(state, size=7, parent=self)
        lay.addWidget(dot)

        col = QVBoxLayout()
        col.setSpacing(1)
        name_lbl = QLabel(name, self)
        name_lbl.setStyleSheet(f"color: {T.FG_PRIMARY}; font-weight: 500; background: transparent;")
        sub_lbl = QLabel(subtitle, self)
        sub_lbl.setProperty("role", "hint")
        col.addWidget(name_lbl)
        col.addWidget(sub_lbl)
        lay.addLayout(col, 1)

        if action_text and on_action is not None:
            btn = QPushButton(action_text, self)
            btn.setProperty("variant", "ghost")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                f"color: {T.ACCENT_TEXT}; font-size: {T.FS_SMALL}px; "
                f"padding: 3px 8px; border-radius: {T.RADIUS_XS}px;"
            )
            btn.clicked.connect(lambda: on_action(member_id))
            lay.addWidget(btn)


class ToggleSwitch(QCheckBox):
    """KOOK/Discord 风格胶囊开关，兼容 QCheckBox 的 checked / toggled 接口。"""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumHeight(26)

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        text_w = fm.horizontalAdvance(self.text()) if self.text() else 0
        return QSize(42 + (10 + text_w if text_w else 0), max(26, fm.height() + 8))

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
        tw, th = 36, 20
        ty = (self.height() - th) // 2
        checked = self.isChecked()
        enabled = self.isEnabled()

        track_color = QColor(T.ACCENT if checked else T.BORDER_INPUT)
        if not enabled:
            track_color = QColor(T.BG_RAISED)
        if self.hasFocus() and enabled:
            p.setPen(QPen(QColor(T.BORDER_FOCUS), 2))
        else:
            p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track_color)
        p.drawRoundedRect(1, ty, tw, th, th / 2.0, th / 2.0)

        knob = 14
        kx = (tw - knob - 2) if checked else 4
        ky = ty + (th - knob) // 2
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(T.FG_ON_ACCENT if enabled else T.FG_DISABLED))
        p.drawEllipse(kx, ky, knob, knob)

        if self.text():
            p.setPen(QColor(T.FG_PRIMARY if enabled else T.FG_DISABLED))
            text_rect = QRect(tw + 10, 0, max(0, self.width() - tw - 10), self.height())
            p.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())


class ShareInviteBanner(QFrame):
    """控制台内可键盘聚焦的共享邀请镜像横幅（配合非抢焦点 ShareInviteToast 使用）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "invite-banner")
        self.setAccessibleName("待处理共享邀请")
        self._invites: list[tuple[str, str, str, Callable[[], None], Callable[[], None]]] = []

        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(10)

        self._badge = PillBadge("共享邀请", tone="accent", parent=self)
        lay.addWidget(self._badge)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        self._title_lbl = QLabel("队友请求看你的画面", self)
        self._title_lbl.setProperty("role", "heading")
        self._body_lbl = QLabel("", self)
        self._body_lbl.setProperty("role", "muted")
        self._body_lbl.setWordWrap(True)
        text_col.addWidget(self._title_lbl)
        text_col.addWidget(self._body_lbl)
        lay.addLayout(text_col, 1)

        self.decline_btn = QPushButton("暂不", self)
        self.decline_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.decline_btn.setAutoDefault(True)
        self.decline_btn.setAccessibleName("暂不开启共享")
        self.decline_btn.clicked.connect(self._on_decline_clicked)
        lay.addWidget(self.decline_btn)

        self.accept_btn = QPushButton("开启共享", self)
        self.accept_btn.setProperty("variant", "primary")
        self.accept_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.accept_btn.setAutoDefault(True)
        self.accept_btn.setAccessibleName("接受邀请并开启共享")
        self.accept_btn.clicked.connect(self._on_accept_clicked)
        lay.addWidget(self.accept_btn)

        self.setVisible(False)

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
            self.setVisible(False)
            return
        _iid, requester, channel_name, _acc, _dec = self._invites[0]
        extra = "（另有 %d 条）" % (len(self._invites) - 1) if len(self._invites) > 1 else ""
        self._badge.setText("共享邀请%s" % extra)
        self._body_lbl.setText("%s 在频道「%s」中邀请你开启屏幕共享（Enter 确认，Esc 婉拒）。" % (requester, channel_name))
        self.setVisible(True)

    def _on_accept_clicked(self) -> None:
        if not self._invites:
            return
        _iid, _req, _ch, on_accept, _on_decline = self._invites.pop(0)
        self._sync_view()
        on_accept()

    def _on_decline_clicked(self) -> None:
        if not self._invites:
            return
        _iid, _req, _ch, _on_accept, on_decline = self._invites.pop(0)
        self._sync_view()
        on_decline()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._invites:
            self._on_decline_clicked()
            event.accept()
            return
        super().keyPressEvent(event)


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
        self.setMinimumWidth(440)
        self.setMaximumWidth(540)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.SP_XL, T.SP_XL, T.SP_XL, T.SP_XL)
        lay.setSpacing(T.SP_M)

        badge = PillBadge("快速开黑同屏", tone="accent", parent=self)
        lay.addWidget(badge, alignment=Qt.AlignmentFlag.AlignHCenter)

        t = QLabel(title, self)
        t.setProperty("role", "display")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(t)

        desc = QLabel(description, self)
        desc.setProperty("role", "muted")
        desc.setWordWrap(True)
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

        if secondary_text and on_secondary is not None:
            sec = QPushButton(secondary_text, self)
            sec.setMinimumHeight(34)
            sec.setCursor(Qt.CursorShape.PointingHandCursor)
            sec.clicked.connect(on_secondary)
            btn_row.addWidget(sec)
        lay.addLayout(btn_row)


class ClientMetricRow(QFrame):
    """共享端在线观看者遥测行。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "row")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(10)

        self._dot = StatusDot("online", size=7, parent=self)
        lay.addWidget(self._dot)

        self._name = QLabel("", self)
        self._name.setStyleSheet(f"color: {T.FG_PRIMARY}; font-weight: 600; background: transparent;")
        self._name.setMinimumWidth(84)
        lay.addWidget(self._name)

        self._addr = QLabel("", self)
        self._addr.setProperty("role", "mono")
        lay.addWidget(self._addr, 1)

        self._uptime = QLabel("", self)
        self._uptime.setProperty("role", "mono")
        lay.addWidget(self._uptime)

        self._rate = QLabel("", self)
        self._rate.setProperty("role", "mono")
        self._rate.setMinimumWidth(78)
        self._rate.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self._rate)

        self._total = QLabel("", self)
        self._total.setProperty("role", "mono")
        self._total.setMinimumWidth(68)
        self._total.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self._total)

        self._badge = PillBadge("正常", tone="online", parent=self)
        lay.addWidget(self._badge)

    def update_data(
        self,
        name: str,
        addr: str,
        uptime: str,
        rate: str,
        total: str,
        quality: str,
        quality_ok: bool = True,
    ) -> None:
        self._name.setText(name)
        self._addr.setText(addr)
        self._uptime.setText(uptime)
        self._rate.setText(rate)
        self._total.setText(total)
        self._badge.setText(quality)
        if quality_ok:
            self._dot.set_state("online")
            self._badge.set_tone("online")
        else:
            self._dot.set_state("busy")
            self._badge.set_tone("busy")


class VideoCanvas(QWidget):
    """高性能自绘视频画布：复用自有 QImage 缓冲 + 直接 QPainter 缩放，零每帧 QPixmap 分配。

    正确性保障：
    1. 始终使用自有 `QImage(w, h, Format_BGR888)`，杜绝 PySide6 裸指针悬空崩溃；
    2. 按 `bytesPerLine()` 逐行写入（w*3 非 4 字节对齐如 854x480 时不错位、不越界）；
    3. 对非 C 连续的 PyAV 视图自动 `np.ascontiguousarray`；
    4. 帧尺寸未变时原地复用 `self._image`，60fps 零堆分配抖动。
    """

    def __init__(
        self,
        placeholder: str = "",
        *,
        keep_aspect: bool = False,
        rounded: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._img_shape: tuple[int, int] = (0, 0)
        self._placeholder = placeholder
        self._keep_aspect = keep_aspect
        self._rounded = rounded
        self.has_frame = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, not rounded)

    def set_frame(self, frame_bgr: FrameBGR) -> bool:
        """将 (h, w, 3) uint8 BGR 帧安全写入复用 QImage 并触发重绘。"""
        if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3:
            return False
        h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        if w <= 0 or h <= 0:
            return False

        if self._image is None or self._img_shape != (w, h):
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
        self.update()
        return True

    def set_placeholder(self, text: str) -> None:
        """清空视频帧并显示居中提示文字。"""
        changed = self.has_frame or text != self._placeholder
        self.has_frame = False
        self._placeholder = text
        if changed:
            self.update()

    def current_image(self) -> QImage | None:
        """返回当前复用缓冲中的 QImage（无画面时返回 None，便于单测像素校验）。"""
        return self._image if self.has_frame else None

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        rect = self.rect()
        p.fillRect(rect, QColor(T.BG_DEEP))

        if self.has_frame and self._image is not None and not self._image.isNull():
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            if self._keep_aspect:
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
            p.drawImage(target, self._image)
        else:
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

    def debug_state(self) -> dict[str, Any]:
        return {
            "has_frame": self.has_frame,
            "img_shape": self._img_shape,
            "placeholder": self._placeholder,
        }
