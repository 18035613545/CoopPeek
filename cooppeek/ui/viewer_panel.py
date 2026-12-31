# -*- coding: utf-8 -*-
"""观看端控制台（KOOK/Discord 精修三栏）：左频道轨 + 中间小队与源列表 + 右侧实时舞台与布局控制。"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QImage, QResizeEvent
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from cooppeek.core.constants import APP_NAME
from cooppeek.media.capture import FrameBGR
from cooppeek.protocol.messages import RoomMember
from cooppeek.ui import tokens as T
from cooppeek.ui.overlay import NUDGE_STEP
from cooppeek.ui.widgets import (
    AuthBanner,
    ChannelRailButton,
    EmptyStateCard,
    HotkeyConflictBanner,
    HotkeyInputRow,
    IconButton,
    KickBanner,
    MemberRow,
    PillBadge,
    ReconnectBanner,
    SectionCard,
    ShareInviteBanner,
    SourceRow,
    StatusBarMessage,
    TlsTrustBanner,
    ToggleSwitch,
    ValidationBanner,
    VideoCanvas,
    bind_accessible_label,
    channel_status_label,
    get_announcer,
    plain_label,
    plain_tooltip,
)
from cooppeek.viewer.channel import ChannelSnapshot
from cooppeek.viewer.controller import ALPHA_MAX, ALPHA_MIN, LAYOUT_PRESETS, WIDTH_MAX, WIDTH_MIN
from cooppeek.viewer.hotkeys import DEFAULT_HOTKEY_BINDINGS, HOTKEY_ACTION_LABELS, HOTKEY_SPECS

_WidgetT = TypeVar("_WidgetT", bound=QWidget)


@dataclass(frozen=True, slots=True)
class _MemberRowSpec:
    """成员行渲染与操作按钮状态规格。"""

    member_id: str
    display_name: str
    state: str
    sub: str
    action_text: str
    on_action: Callable[[str], None] | None
    action_enabled: bool
    is_request_btn: bool


def _remove_and_delete(lay: QVBoxLayout, widget: QWidget) -> None:
    lay.removeWidget(widget)
    widget.hide()
    widget.deleteLater()


class ViewerPanelWindow(QWidget):
    """三栏式观看端控制台，纯信号驱动、零阻塞 I/O。"""

    MEMBER_REQUEST_COOLDOWN_S: float = 5.0

    sig_select_channel = Signal(int)
    sig_add_channel = Signal()
    sig_remove_channel = Signal(int)
    sig_select_source = Signal(str)
    sig_next_source = Signal()
    sig_request_member_share = Signal(str)
    sig_toggle_share = Signal(bool)
    sig_switch_share_source = Signal()
    sig_width_changed = Signal(int)
    sig_alpha_changed = Signal(float)
    sig_audio_muted_toggled = Signal(bool)
    sig_audio_volume_changed = Signal(float)
    sig_preset_clicked = Signal(str)
    sig_click_through_toggled = Signal(bool)
    sig_panel_topmost_toggled = Signal(bool)
    sig_toggle_panel = Signal()
    sig_overlay_visible_toggled = Signal(bool)
    sig_open_stage = Signal()
    sig_toggle_stage_fullscreen = Signal()
    sig_snap_overlay_corner = Signal(str)
    sig_nudge_overlay_pos = Signal(int, int)
    sig_reset_overlay_pos = Signal()
    sig_hotkey_changed = Signal(str, str)
    sig_hotkey_capture_changed = Signal(bool)
    sig_hotkeys_reset = Signal()
    sig_open_about = Signal()
    sig_copy_diag = Signal()
    sig_export_diag = Signal()
    sig_open_logs_dir = Signal()
    sig_open_update = Signal()
    sig_retry_auth = Signal()
    sig_reconnect_channel = Signal()
    sig_switch_account = Signal()
    sig_reconnect = Signal()
    sig_reverify_tls = Signal()
    sig_update_tls_pin = Signal()
    sig_hidden_to_tray = Signal()
    sig_closing = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(T.VIEWER_PANEL_MIN_W, T.VIEWER_PANEL_MIN_H)
        self.resize(940, 610)

        self._active_idx = 0
        self._share_enabled = False
        self._share_pending = False
        self._share_channel_connected = True
        self._last_share_state: tuple[bool, bool, bool, str, str, bool, bool] | None = None
        self._last_share_warning: tuple[str, str] = ("", "")
        self._member_request_cooldown_s = self.MEMBER_REQUEST_COOLDOWN_S
        self._member_request_cooldowns: dict[tuple[int, str], float] = {}
        self._member_request_buttons: dict[str, QPushButton] = {}
        self._member_cooldown_timer = QTimer(self)
        self._member_cooldown_timer.setSingleShot(True)
        self._member_cooldown_timer.timeout.connect(self._refresh_member_request_cooldowns)
        self._hide_to_tray_enabled = False
        self._force_close = False
        self._preset_buttons: dict[str, QPushButton] = {}
        self._corner_buttons: dict[str, QPushButton] = {}
        self._hotkey_rows: dict[str, HotkeyInputRow] = {}
        self._hotkey_inputs: dict[str, QLineEdit] = {}
        self._hotkey_conflict_badges: dict[str, PillBadge] = {}
        self._hotkey_values: dict[str, str] = dict(DEFAULT_HOTKEY_BINDINGS)
        self._rail_buttons: list[ChannelRailButton] = []
        self._rail_keys: list[tuple[str, str]] = []
        self._source_rows: dict[str, SourceRow] = {}
        self._source_order: list[str] = []
        self._member_rows: dict[str, MemberRow] = {}
        self._member_order: list[str] = []
        self._members_empty_label: QLabel | None = None
        self._last_announced_status_key: tuple[str, str] | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        root.addLayout(body, 1)

        # ==================== 1. 最左频道图标轨 ====================
        rail = QFrame(self)
        rail.setProperty("role", "rail")
        self._rail = rail
        rail_lay = QVBoxLayout(rail)
        rail_lay.setContentsMargins(0, 12, 0, 12)
        rail_lay.setSpacing(8)

        brand = plain_label("CP", rail, role="brand-badge")
        brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand.ensurePolished()
        brand_fm = brand.fontMetrics()
        brand_side = max(38, brand_fm.height() + 10, brand_fm.horizontalAdvance("CP") + 12)
        brand.setMinimumSize(brand_side, brand_side)
        brand.setStyleSheet(
            f"background-color: {T.ACCENT_MUTED}; color: {T.ACCENT_TEXT}; "
            f"border: 1px solid {T.BORDER_FOCUS}; border-radius: 12px; font-weight: 800;"
        )
        rail_lay.addWidget(brand, alignment=Qt.AlignmentFlag.AlignHCenter)

        self._rail_min_w = max(T.ICON_RAIL_W, brand_side + 22)
        rail.setMinimumWidth(self._rail_min_w)
        rail.setMaximumWidth(self._rail_min_w)

        div_top = QFrame(rail)
        div_top.setProperty("role", "divider")
        div_top.setFixedWidth(28)
        rail_lay.addWidget(div_top, alignment=Qt.AlignmentFlag.AlignHCenter)

        rail_scroll = QScrollArea(rail)
        rail_scroll.setWidgetResizable(True)
        rail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        rail_container = QWidget(rail_scroll)
        rail_container.setProperty("role", "transparent")
        self._rail_box = QVBoxLayout(rail_container)
        self._rail_box.setContentsMargins(0, 2, 0, 2)
        self._rail_box.setSpacing(6)
        self._rail_box.addStretch(1)
        rail_scroll.setWidget(rail_container)
        rail_lay.addWidget(rail_scroll, 1)

        self._add_btn = IconButton(
            "+",
            "加入房间 / 添加频道",
            variant="rail-icon",
            parent=rail,
        )
        self._add_btn.setMinimumSize(brand_side, brand_side)
        self._add_btn.clicked.connect(self.sig_add_channel.emit)
        rail_lay.addWidget(self._add_btn, alignment=Qt.AlignmentFlag.AlignHCenter)

        self._about_btn = IconButton(
            "?",
            "关于 CoopPeek",
            variant="ghost",
            parent=rail,
        )
        self._about_btn.setMinimumSize(
            max(34, brand_fm.height() + 8), max(30, brand_fm.height() + 8)
        )
        self._about_btn.clicked.connect(self.sig_open_about.emit)
        rail_lay.addWidget(self._about_btn, alignment=Qt.AlignmentFlag.AlignHCenter)

        body.addWidget(rail)

        # ==================== 2. 中间小队与源侧栏 ====================
        sidebar = QFrame(self)
        sidebar.setProperty("role", "sidebar")
        sidebar.setMinimumWidth(T.SIDEBAR_W_COMPACT)
        sidebar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self._sidebar = sidebar
        sb_lay = QVBoxLayout(sidebar)
        sb_lay.setContentsMargins(0, 0, 0, 0)
        sb_lay.setSpacing(0)

        sb_hdr = QFrame(sidebar)
        sb_hdr.setProperty("role", "topbar")
        sb_hdr_lay = QHBoxLayout(sb_hdr)
        sb_hdr_lay.setContentsMargins(14, 12, 10, 12)
        sb_hdr_lay.setSpacing(6)
        self._room_title = plain_label("未加入房间", sb_hdr, role="heading")
        self._room_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        sb_hdr_lay.addWidget(self._room_title, 1)
        self._remove_btn = QPushButton("移除", sb_hdr)
        self._remove_btn.setProperty("variant", "ghost")
        self._remove_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._remove_btn.setToolTip("删除当前选中的频道")
        self._remove_btn.clicked.connect(lambda: self.sig_remove_channel.emit(self._active_idx))
        sb_hdr_lay.addWidget(self._remove_btn)
        sb_lay.addWidget(sb_hdr)

        sb_scroll = QScrollArea(sidebar)
        sb_scroll.setWidgetResizable(True)
        sb_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._sb_scroll = sb_scroll
        sb_inner = QWidget(sb_scroll)
        sb_inner.setProperty("role", "transparent")
        sb_inner_lay = QVBoxLayout(sb_inner)
        sb_inner_lay.setContentsMargins(10, 12, 10, 12)
        sb_inner_lay.setSpacing(10)

        src_cap = plain_label("画面源", sb_inner, role="section-cap")
        sb_inner_lay.addWidget(src_cap)
        self._sources_box = QVBoxLayout()
        self._sources_box.setSpacing(4)
        sb_inner_lay.addLayout(self._sources_box)

        mem_cap = plain_label("房间成员", sb_inner, role="section-cap")
        sb_inner_lay.addWidget(mem_cap)
        self._members_box = QVBoxLayout()
        self._members_box.setSpacing(4)
        sb_inner_lay.addLayout(self._members_box)
        sb_inner_lay.addStretch(1)
        sb_scroll.setWidget(sb_inner)
        sb_lay.addWidget(sb_scroll, 1)

        # 底部常驻「共享我的屏幕」控制坞
        dock = QFrame(sidebar)
        dock.setProperty("role", "dock")
        dock_lay = QVBoxLayout(dock)
        dock_lay.setContentsMargins(10, 10, 10, 10)
        dock_lay.setSpacing(6)

        self._share_status_row = QWidget(dock)
        self._share_status_row.setProperty("role", "transparent")
        st_row_lay = QHBoxLayout(self._share_status_row)
        st_row_lay.setContentsMargins(0, 0, 0, 0)
        st_row_lay.setSpacing(6)
        self._share_live_badge = PillBadge("共享中", tone="online", parent=self._share_status_row)
        st_row_lay.addWidget(self._share_live_badge, 0, Qt.AlignmentFlag.AlignLeft)
        st_row_lay.addStretch(1)
        self._share_quality_lbl = plain_label("", self._share_status_row, role="hint")
        st_row_lay.addWidget(self._share_quality_lbl, 0, Qt.AlignmentFlag.AlignRight)
        self._share_status_row.setVisible(False)
        dock_lay.addWidget(self._share_status_row)

        self._share_hint = plain_label(
            "开启后房间内队友可直接切到你的视角",
            dock,
            role="hint",
            word_wrap=True,
        )
        dock_lay.addWidget(self._share_hint)

        # 共享窗口状态内联警告条（最小化 / 离屏 / 已关闭 / 句柄无效）
        self._share_warn_box = QFrame(dock)
        self._share_warn_box.setProperty("role", "share-warn")
        warn_lay = QVBoxLayout(self._share_warn_box)
        warn_lay.setContentsMargins(8, 6, 8, 6)
        warn_lay.setSpacing(4)
        self._share_warn_lbl = plain_label("", self._share_warn_box, word_wrap=True)
        warn_lay.addWidget(self._share_warn_lbl)
        self._share_warn_action_btn = QPushButton("重新选择源", self._share_warn_box)
        self._share_warn_action_btn.setProperty("variant", "row-action")
        self._share_warn_action_btn.setMinimumHeight(T.MIN_TARGET_SIZE)
        self._share_warn_action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._share_warn_action_btn.setToolTip("打开共享源选择器重新选择窗口或屏幕")
        self._share_warn_action_btn.clicked.connect(self._on_share_warn_action_clicked)
        warn_lay.addWidget(self._share_warn_action_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self._share_warn_box.setVisible(False)
        dock_lay.addWidget(self._share_warn_box)

        self._share_actions_lay = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._share_actions_lay.setContentsMargins(0, 0, 0, 0)
        self._share_actions_lay.setSpacing(6)
        self._switch_share_btn = QPushButton("更换源", dock)
        self._switch_share_btn.setMinimumHeight(30)
        self._switch_share_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._switch_share_btn.setToolTip("直接更换共享的窗口或屏幕，无需先停止")
        self._switch_share_btn.clicked.connect(self._on_switch_share_clicked)
        self._switch_share_btn.setVisible(False)
        self._share_actions_lay.addWidget(self._switch_share_btn, 1)

        self._share_btn = QPushButton("共享我的屏幕", dock)
        self._share_btn.setProperty("variant", "primary")
        self._share_btn.setMinimumHeight(32)
        self._share_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._share_btn.clicked.connect(self._on_share_clicked)
        self._share_actions_lay.addWidget(self._share_btn, 1)
        dock_lay.addLayout(self._share_actions_lay)
        sb_lay.addWidget(dock)

        body.addWidget(sidebar)

        # ==================== 3. 右侧主内容舞台 ====================
        stage_col = QVBoxLayout()
        stage_col.setContentsMargins(0, 0, 0, 0)
        stage_col.setSpacing(0)

        self.invite_banner = ShareInviteBanner(self)
        stage_col.addWidget(self.invite_banner)

        self.hotkey_banner = HotkeyConflictBanner(self)
        stage_col.addWidget(self.hotkey_banner)

        self._stage_stack = QStackedWidget(self)
        stage_col.addWidget(self._stage_stack, 1)
        body.addLayout(stage_col, 1)

        # 3A: 空态引导页（包裹滚动区，保证 200% 字号在紧凑高度下不挤压状态栏或裁剪）
        empty_scroll = QScrollArea(self)
        empty_scroll.setWidgetResizable(True)
        empty_page = QWidget(empty_scroll)
        el = QVBoxLayout(empty_page)
        el.setContentsMargins(24, 24, 24, 24)
        el.addStretch(1)
        self._empty_card = EmptyStateCard(
            "还没有加入任何开黑频道",
            "让房主点击「复制 CP3 邀请码」，粘贴邀请码或输入地址即可在游戏里同屏看到队友视角。",
            "粘贴邀请码 / 加入房间",
            self.sig_add_channel.emit,
            secondary_text="查看关于与快捷键",
            on_secondary=self.sig_open_about.emit,
            parent=empty_page,
        )
        self._empty_cta_btn = self._empty_card.cta_btn
        el.addWidget(self._empty_card, alignment=Qt.AlignmentFlag.AlignHCenter)
        el.addStretch(1)
        empty_scroll.setWidget(empty_page)
        self._stage_stack.addWidget(empty_scroll)

        # 3B: 活跃频道主舞台
        stage_page = QWidget(self)
        self._stage_page = stage_page
        st_lay = QVBoxLayout(stage_page)
        st_lay.setContentsMargins(0, 0, 0, 0)
        st_lay.setSpacing(0)

        topbar = QFrame(stage_page)
        topbar.setProperty("role", "topbar")
        self._topbar_lay = QBoxLayout(QBoxLayout.Direction.LeftToRight, topbar)
        self._topbar_lay.setContentsMargins(16, 10, 14, 10)
        self._topbar_lay.setSpacing(8)

        tb_head_row = QHBoxLayout()
        tb_head_row.setContentsMargins(0, 0, 0, 0)
        tb_head_row.setSpacing(8)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self._chan_title = plain_label("频道", topbar, role="title")
        self._chan_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._chan_addr = plain_label("—", topbar, role="mono")
        self._chan_addr.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title_col.addWidget(self._chan_title)
        title_col.addWidget(self._chan_addr)
        tb_head_row.addLayout(title_col, 1)

        self._update_btn = QPushButton("发现新版本", topbar)
        self._update_btn.setProperty("variant", "pill")
        self._update_btn.setVisible(False)
        self._update_btn.clicked.connect(self.sig_open_update.emit)
        tb_head_row.addWidget(self._update_btn)

        self._switch_account_btn = QPushButton("切换账号", topbar)
        self._switch_account_btn.setProperty("variant", "ghost")
        self._switch_account_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._switch_account_btn.setAccessibleName("切换当前频道登录账号")
        self._switch_account_btn.setVisible(False)
        self._switch_account_btn.clicked.connect(self.sig_switch_account.emit)
        tb_head_row.addWidget(self._switch_account_btn)

        self._diag_btn = QPushButton("诊断", topbar)
        self._diag_btn.setProperty("variant", "ghost")
        self._diag_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._diag_btn.setAccessibleName("诊断与日志操作")
        self._diag_menu = QMenu(self._diag_btn)
        self._act_copy_diag = self._diag_menu.addAction("复制诊断摘要")
        self._act_copy_diag.triggered.connect(self.sig_copy_diag.emit)
        self._act_export_diag = self._diag_menu.addAction("导出诊断包 (.zip)…")
        self._act_export_diag.triggered.connect(self.sig_export_diag.emit)
        self._diag_menu.addSeparator()
        self._act_open_logs_dir = self._diag_menu.addAction("打开日志目录")
        self._act_open_logs_dir.triggered.connect(self.sig_open_logs_dir.emit)
        self._diag_btn.setMenu(self._diag_menu)
        tb_head_row.addWidget(self._diag_btn)

        tb_badges_row = QHBoxLayout()
        tb_badges_row.setContentsMargins(0, 0, 0, 0)
        tb_badges_row.setSpacing(6)
        self._badge_status = PillBadge(
            "未连接", tone="neutral", show_tone_marker=True, parent=topbar
        )
        self._badge_metrics = PillBadge("— fps · — ms", tone="neutral", parent=topbar)
        self._badge_codec = PillBadge("—", tone="neutral", parent=topbar)
        tb_badges_row.addWidget(self._badge_status)
        tb_badges_row.addWidget(self._badge_metrics)
        tb_badges_row.addWidget(self._badge_codec)
        self._tb_badges_row = tb_badges_row

        self._topbar_lay.addLayout(tb_head_row, 1)
        self._topbar_lay.addLayout(tb_badges_row)
        st_lay.addWidget(topbar)

        self.auth_banner = AuthBanner(stage_page)
        self.auth_banner.retry_clicked.connect(self.sig_retry_auth.emit)
        self.auth_banner.switch_account_clicked.connect(self.sig_switch_account.emit)
        st_lay.addWidget(self.auth_banner)

        self.kick_banner = KickBanner(stage_page)
        self.kick_banner.reconnect_clicked.connect(self.sig_reconnect_channel.emit)
        self.kick_banner.switch_account_clicked.connect(self.sig_switch_account.emit)
        st_lay.addWidget(self.kick_banner)

        self.tls_banner = TlsTrustBanner(stage_page)
        self.tls_banner.verify_clicked.connect(self.sig_reverify_tls.emit)
        self.tls_banner.update_pin_clicked.connect(self.sig_update_tls_pin.emit)
        st_lay.addWidget(self.tls_banner)

        self.reconnect_banner = ReconnectBanner(stage_page)
        self.reconnect_banner.reconnect_clicked.connect(self.sig_reconnect.emit)
        st_lay.addWidget(self.reconnect_banner)

        content_scroll = QScrollArea(stage_page)
        content_scroll.setWidgetResizable(True)
        content_inner = QWidget(content_scroll)
        ci_lay = QVBoxLayout(content_inner)
        ci_lay.setContentsMargins(18, 16, 18, 16)
        ci_lay.setSpacing(14)

        # 实时画面预览卡片
        preview_card = SectionCard(
            "当前视角预览", "与右上角悬浮窗保持实时同步", parent=content_inner
        )
        preview_actions = QHBoxLayout()
        preview_actions.setSpacing(6)
        self._popout_stage_btn = QPushButton("弹出窗口", preview_card)
        self._popout_stage_btn.setProperty("variant", "row-action")
        self._popout_stage_btn.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
        self._popout_stage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._popout_stage_btn.setToolTip("在独立可缩放窗口中观看当前画面")
        self._popout_stage_btn.setAccessibleName("弹出独立舞台窗口")
        self._popout_stage_btn.clicked.connect(self.sig_open_stage.emit)
        preview_actions.addWidget(self._popout_stage_btn)

        self._fullscreen_stage_btn = QPushButton("全屏", preview_card)
        self._fullscreen_stage_btn.setProperty("variant", "row-action")
        self._fullscreen_stage_btn.setMinimumSize(T.MIN_TARGET_SIZE, T.MIN_TARGET_SIZE)
        self._fullscreen_stage_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fullscreen_stage_btn.setToolTip("全屏观看当前画面（双击预览画面或按快捷键切换）")
        self._fullscreen_stage_btn.setAccessibleName("全屏观看当前画面")
        self._fullscreen_stage_btn.clicked.connect(self.sig_toggle_stage_fullscreen.emit)
        preview_actions.addWidget(self._fullscreen_stage_btn)
        preview_card.header_row.addLayout(preview_actions)

        self.preview_canvas = VideoCanvas(
            placeholder="连接成功后此处实时预览队友画面",
            keep_aspect=True,
            rounded=True,
            accessible_name="实时画面预览",
            parent=preview_card,
        )
        self.preview_canvas.setMinimumHeight(210)
        self.preview_canvas.setMaximumHeight(280)
        self.preview_canvas.double_clicked.connect(self.sig_toggle_stage_fullscreen.emit)
        preview_card.body.addWidget(self.preview_canvas)
        ci_lay.addWidget(preview_card)

        # 控制卡片响应式网格（宽屏双列并排，紧凑宽度单列堆叠防止按钮裁剪）
        self._cards_grid = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._cards_grid.setSpacing(14)
        grid = self._cards_grid

        # 左卡：悬浮窗尺寸与透明度
        layout_card = SectionCard("悬浮窗外观", "一键套用常用布局或精细调节", parent=content_inner)
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        for key, (label, width, _alpha) in LAYOUT_PRESETS.items():
            btn = QPushButton("%s %d" % (label, width), layout_card)
            btn.setProperty("variant", "pill")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self._on_preset_button_clicked(k))
            self._preset_buttons[key] = btn
            preset_row.addWidget(btn, 1)
        layout_card.body.addLayout(preset_row)

        self._width_slider = QSlider(Qt.Orientation.Horizontal, layout_card)
        self._width_slider.setRange(WIDTH_MIN, WIDTH_MAX)
        self._width_slider.setValue(480)
        self._width_slider.valueChanged.connect(self._on_width_slider)

        w_row = QHBoxLayout()
        w_row.addWidget(
            bind_accessible_label(
                "显示宽度",
                self._width_slider,
                description="调节悬浮窗显示宽度（像素）",
                parent=layout_card,
            )
        )
        self._width_val = plain_label("480 px", layout_card, role="mono")
        w_row.addStretch(1)
        w_row.addWidget(self._width_val)
        layout_card.body.addLayout(w_row)
        layout_card.body.addWidget(self._width_slider)

        self._alpha_slider = QSlider(Qt.Orientation.Horizontal, layout_card)
        self._alpha_slider.setRange(int(round(ALPHA_MIN * 100)), int(round(ALPHA_MAX * 100)))
        self._alpha_slider.setValue(90)
        self._alpha_slider.valueChanged.connect(self._on_alpha_slider)

        a_row = QHBoxLayout()
        a_row.addWidget(
            bind_accessible_label(
                "不透明度",
                self._alpha_slider,
                description="调节悬浮窗不透明度（百分比）",
                parent=layout_card,
            )
        )
        self._alpha_val = plain_label("90%", layout_card, role="mono")
        a_row.addStretch(1)
        a_row.addWidget(self._alpha_val)
        layout_card.body.addLayout(a_row)
        layout_card.body.addWidget(self._alpha_slider)

        self._chk_mute = ToggleSwitch("静音伴音", layout_card)
        self._chk_mute.setChecked(False)
        self._chk_mute.toggled.connect(self.sig_audio_muted_toggled.emit)
        layout_card.body.addWidget(self._chk_mute)

        self._volume_slider = QSlider(Qt.Orientation.Horizontal, layout_card)
        self._volume_slider.setRange(0, 100)
        self._volume_slider.setValue(100)
        self._volume_slider.valueChanged.connect(self._on_volume_slider)

        v_row = QHBoxLayout()
        v_row.addWidget(
            bind_accessible_label(
                "伴音音量",
                self._volume_slider,
                description="调节伴音播放音量（百分比）",
                parent=layout_card,
            )
        )
        self._volume_val = plain_label("100%", layout_card, role="mono")
        v_row.addStretch(1)
        v_row.addWidget(self._volume_val)
        layout_card.body.addLayout(v_row)
        layout_card.body.addWidget(self._volume_slider)
        layout_card.body.addStretch(1)
        grid.addWidget(layout_card, 1)

        # 右卡：交互与热键（镜像悬浮窗快捷栏与无鼠标微调，满足 WCAG G202 键盘全可控）
        inter_card = SectionCard("窗口与交互", "游戏内推荐开启鼠标穿透防误触", parent=content_inner)
        self._chk_ct = ToggleSwitch("悬浮窗鼠标穿透（Ctrl+Alt+X）", inter_card)
        self._chk_ct.setChecked(True)
        self._chk_ct.toggled.connect(self.sig_click_through_toggled.emit)
        inter_card.body.addWidget(self._chk_ct)

        self._chk_overlay_vis = ToggleSwitch("显示悬浮窗（Ctrl+Alt+O）", inter_card)
        self._chk_overlay_vis.setChecked(True)
        self._chk_overlay_vis.toggled.connect(self.sig_overlay_visible_toggled.emit)
        inter_card.body.addWidget(self._chk_overlay_vis)

        self._chk_top = ToggleSwitch("控制台窗口置顶", inter_card)
        self._chk_top.setChecked(True)
        self._chk_top.toggled.connect(self.sig_panel_topmost_toggled.emit)
        inter_card.body.addWidget(self._chk_top)

        quick_row = QHBoxLayout()
        quick_row.setSpacing(6)
        self._next_source_btn = QPushButton("切换下一视角", inter_card)
        self._next_source_btn.setProperty("variant", "pill")
        self._next_source_btn.setAutoDefault(True)
        self._next_source_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._next_source_btn.setToolTip("切换到下一个可用画面源（对应悬浮窗「切源」按钮）")
        self._next_source_btn.clicked.connect(self.sig_next_source.emit)
        quick_row.addWidget(self._next_source_btn, 1)

        self._toggle_panel_btn = QPushButton("隐藏面板", inter_card)
        self._toggle_panel_btn.setProperty("variant", "pill")
        self._toggle_panel_btn.setAutoDefault(True)
        self._toggle_panel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_panel_btn.setToolTip("隐藏控制面板（对应悬浮窗「面板」按钮 / Ctrl+Alt+P）")
        self._toggle_panel_btn.clicked.connect(self.sig_toggle_panel.emit)
        quick_row.addWidget(self._toggle_panel_btn, 1)
        inter_card.body.addLayout(quick_row)

        corner_row = QHBoxLayout()
        corner_row.setSpacing(4)
        for corner_key, corner_label, acc_name in (
            ("top_left", "左上", "悬浮窗贴靠左上角"),
            ("top_right", "右上", "悬浮窗贴靠右上角"),
            ("bottom_left", "左下", "悬浮窗贴靠左下角"),
            ("bottom_right", "右下", "悬浮窗贴靠右下角"),
        ):
            cbtn = QPushButton(corner_label, inter_card)
            cbtn.setProperty("variant", "pill")
            cbtn.setAutoDefault(True)
            cbtn.setCursor(Qt.CursorShape.PointingHandCursor)
            cbtn.setAccessibleName(acc_name)
            cbtn.setToolTip(acc_name)
            cbtn.clicked.connect(
                lambda _c=False, k=corner_key: self.sig_snap_overlay_corner.emit(k)
            )
            self._corner_buttons[corner_key] = cbtn
            corner_row.addWidget(cbtn, 1)
        inter_card.body.addLayout(corner_row)

        pos_row = QHBoxLayout()
        pos_row.setSpacing(4)
        self._nudge_buttons: dict[str, QPushButton] = {}
        for key, label, acc_name, dx, dy in (
            ("left", "←", "悬浮窗向左微调", -NUDGE_STEP, 0),
            ("up", "↑", "悬浮窗向上微调", 0, -NUDGE_STEP),
            ("down", "↓", "悬浮窗向下微调", 0, NUDGE_STEP),
            ("right", "→", "悬浮窗向右微调", NUDGE_STEP, 0),
        ):
            nbtn = QPushButton(label, inter_card)
            nbtn.setProperty("variant", "pill")
            nbtn.setAutoDefault(True)
            nbtn.setFixedWidth(34)
            nbtn.setCursor(Qt.CursorShape.PointingHandCursor)
            nbtn.setAccessibleName(acc_name)
            nbtn.setToolTip("%s（步长 %d px）" % (acc_name, NUDGE_STEP))
            nbtn.clicked.connect(lambda _c=False, x=dx, y=dy: self.sig_nudge_overlay_pos.emit(x, y))
            self._nudge_buttons[key] = nbtn
            pos_row.addWidget(nbtn)

        self._reset_pos_btn = QPushButton("重置位置", inter_card)
        self._reset_pos_btn.setAutoDefault(True)
        self._reset_pos_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_pos_btn.setAccessibleName("重置悬浮窗到右上角")
        self._reset_pos_btn.setToolTip("重置悬浮窗到右上角")
        self._reset_pos_btn.clicked.connect(self.sig_reset_overlay_pos.emit)
        pos_row.addWidget(self._reset_pos_btn, 1)
        inter_card.body.addLayout(pos_row)

        self._hk_hint = plain_label(
            "全局热键：Ctrl+Alt+←/→ 切频道 · ↑/↓ 切视角 · X 切换穿透 · P 显隐面板 · O 显隐悬浮窗 · F 独立舞台全屏 · S 启停共享",
            inter_card,
            role="hint",
            word_wrap=True,
        )
        inter_card.body.addWidget(self._hk_hint)
        inter_card.body.addStretch(1)
        grid.addWidget(inter_card, 1)

        ci_lay.addLayout(grid)

        # 全局热键自定义卡片
        hk_card = SectionCard(
            "全局热键",
            "输入组合键（如 Ctrl+Alt+X）后按回车或点击「应用」保存，按 Esc 或「还原」撤销，留空并应用可清除绑定",
            parent=content_inner,
        )
        self.hotkey_validation_banner = ValidationBanner(hk_card)
        hk_card.body.addWidget(self.hotkey_validation_banner)
        for _hk_id, _mods, _vk, default_label, action in HOTKEY_SPECS:
            action_title = HOTKEY_ACTION_LABELS.get(action, action)
            row = HotkeyInputRow(action, action_title, default_label, parent=hk_card)
            row.sig_apply_requested.connect(self._on_hotkey_apply_requested)
            row.sig_reverted.connect(self._on_hotkey_reverted)
            hk_card.body.addWidget(row)
            self._hotkey_rows[action] = row
            self._hotkey_inputs[action] = row.edit
            self._hotkey_conflict_badges[action] = row.conflict_badge

        hk_foot = QHBoxLayout()
        hk_foot.addStretch(1)
        self._reset_hotkeys_btn = QPushButton("恢复默认热键", hk_card)
        self._reset_hotkeys_btn.setProperty("variant", "ghost")
        self._reset_hotkeys_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_hotkeys_btn.clicked.connect(self.sig_hotkeys_reset.emit)
        hk_foot.addWidget(self._reset_hotkeys_btn)
        hk_card.body.addLayout(hk_foot)
        ci_lay.addWidget(hk_card)

        ci_lay.addStretch(1)
        content_scroll.setWidget(content_inner)
        st_lay.addWidget(content_scroll, 1)
        self._stage_stack.addWidget(stage_page)

        # ==================== 底部状态栏 ====================
        sbar = QFrame(self)
        sbar.setProperty("role", "statusbar")
        sbar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        sb_foot = QHBoxLayout(sbar)
        sb_foot.setContentsMargins(14, 4, 14, 4)
        self._status_bar_label = StatusBarMessage("就绪", parent=sbar)
        sb_foot.addWidget(self._status_bar_label, 1)
        self._status_bar_label.ensurePolished()
        sbar.ensurePolished()
        sbar.setMinimumHeight(max(30, sbar.sizeHint().height()))
        root.addWidget(sbar)

        self.set_channels([], 0)
        self._sync_responsive_layout(self.width())

    # ------------------------- 响应式布局与关闭行为 -------------------------

    def _effective_text_scale(self) -> float:
        pt = self.font().pointSizeF()
        if pt > 0.0:
            return max(T.TEXT_SCALE_MIN, min(T.TEXT_SCALE_MAX, pt / T.FS_BODY_PT))
        return T.TEXT_SCALE_MIN

    def _sync_rail_width(self) -> None:
        rail_w = self._rail_min_w
        if self._rail_buttons:
            if self.isVisible():
                rail_w = max(rail_w, *(btn.sizeHint().width() + 4 for btn in self._rail_buttons))
            else:
                rail_w = max(
                    rail_w,
                    *(
                        max(btn.minimumWidth(), btn._btn.minimumWidth() + 14) + 4
                        for btn in self._rail_buttons
                    ),
                )
        if self._rail.minimumWidth() != rail_w or self._rail.maximumWidth() != rail_w:
            self._rail.setMinimumWidth(rail_w)
            self._rail.setMaximumWidth(rail_w)

    def _sync_responsive_layout(self, width: int) -> None:
        """在紧凑窗口宽度下平滑收窄中间侧栏并切换单列卡片/双行顶栏，保证 640px 宽度不溢出、控件可读。"""
        self._sync_rail_width()
        text_scale = self._effective_text_scale()
        if text_scale <= 1.01:
            min_sb_w = T.SIDEBAR_W_COMPACT
            max_sb_w = T.SIDEBAR_W
        else:
            avail_compact = max(T.SIDEBAR_W_COMPACT, width - self._rail.minimumWidth() - 320)
            min_sb_w = min(int(round(T.SIDEBAR_W_COMPACT * text_scale)), avail_compact)
            max_sb_w = min(
                int(round(T.SIDEBAR_W * text_scale)),
                max(min_sb_w, int(width * 0.42)),
            )

        if width >= T.VIEWER_COMPACT_BREAKPOINT:
            target_sb_w = max_sb_w
        elif width <= T.VIEWER_PANEL_MIN_W:
            target_sb_w = min_sb_w
        else:
            span = max(1, T.VIEWER_COMPACT_BREAKPOINT - T.VIEWER_PANEL_MIN_W)
            ratio = (width - T.VIEWER_PANEL_MIN_W) / float(span)
            target_sb_w = int(round(min_sb_w + (max_sb_w - min_sb_w) * ratio))
        if (
            self._sidebar.minimumWidth() != target_sb_w
            or self._sidebar.maximumWidth() != target_sb_w
        ):
            self._sidebar.setMinimumWidth(target_sb_w)
            self._sidebar.setMaximumWidth(target_sb_w)

        dock_dir = (
            QBoxLayout.Direction.TopToBottom
            if target_sb_w < 210
            else QBoxLayout.Direction.LeftToRight
        )
        if self._share_actions_lay.direction() != dock_dir:
            self._share_actions_lay.setDirection(dock_dir)

        compact_stage = width < 840
        target_dir = (
            QBoxLayout.Direction.TopToBottom if compact_stage else QBoxLayout.Direction.LeftToRight
        )
        if self._cards_grid.direction() != target_dir:
            self._cards_grid.setDirection(target_dir)
        if self._topbar_lay.direction() != target_dir:
            self._topbar_lay.setDirection(target_dir)
            self._tb_badges_row.setAlignment(
                Qt.AlignmentFlag.AlignLeft if compact_stage else Qt.AlignmentFlag.AlignRight
            )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_responsive_layout(self.width())

    def set_hide_to_tray(self, enabled: bool) -> None:
        """设置关闭窗口时是否拦截并隐藏至系统托盘。"""
        self._hide_to_tray_enabled = bool(enabled)

    def allow_close(self) -> None:
        """允许窗口直接关闭（用于托盘菜单「退出」或应用关停）。"""
        self._force_close = True

    def closeEvent(self, event: QCloseEvent) -> None:
        if (
            self._hide_to_tray_enabled
            and not self._force_close
            and QSystemTrayIcon.isSystemTrayAvailable()
        ):
            event.ignore()
            self.hide()
            self.sig_hidden_to_tray.emit()
            return
        self._member_cooldown_timer.stop()
        self.sig_closing.emit()
        super().closeEvent(event)

    # ------------------------- 焦点保持与 Tab 顺序同步 -------------------------

    def _is_focus_within(self, widget: QWidget | None) -> bool:
        if widget is None:
            return False
        focused = self.focusWidget()
        if focused is None:
            return False
        return focused is widget or widget.isAncestorOf(focused)

    @staticmethod
    def _focus_target_for(widget: QWidget | None) -> QWidget | None:
        if widget is None:
            return None
        if isinstance(widget, ChannelRailButton):
            return widget._btn
        if isinstance(widget, MemberRow):
            return widget.action_btn
        return widget

    @staticmethod
    def _is_excluded(widget: QWidget, exclude: set[QWidget]) -> bool:
        for ex in exclude:
            if widget is ex or ex.isAncestorOf(widget):
                return True
        return False

    def _is_focusable_target(self, widget: QWidget | None, *, exclude: set[QWidget]) -> bool:
        if widget is None:
            return False
        if self._is_excluded(widget, exclude):
            return False
        if not widget.isEnabled() or widget.isHidden() or not widget.isVisibleTo(self):
            return False
        return widget.focusPolicy() != Qt.FocusPolicy.NoFocus

    def _default_focus_fallbacks(self) -> list[QWidget | None]:
        if self._stage_stack.currentIndex() == 0:
            return [self._empty_cta_btn, self._add_btn, self._about_btn]
        return [self._share_btn, self._remove_btn, self._add_btn, self._about_btn]

    def _pick_focus_target(
        self,
        candidates: Sequence[QWidget | None],
        *,
        exclude: set[QWidget],
    ) -> QWidget | None:
        for cand in (*candidates, *self._default_focus_fallbacks()):
            target = self._focus_target_for(cand)
            if self._is_focusable_target(target, exclude=exclude):
                return target
        return None

    def _relocate_focus_if_within(
        self,
        losing: QWidget | Sequence[QWidget],
        candidates: Sequence[QWidget | None] = (),
    ) -> bool:
        """焦点位于即将移除、隐藏或禁用的控件内时，将焦点迁移至逻辑相邻或兜底控件。"""
        losing_list = [losing] if isinstance(losing, QWidget) else list(losing)
        if not any(self._is_focus_within(w) for w in losing_list):
            return False
        target = self._pick_focus_target(candidates, exclude=set(losing_list))
        if target is not None:
            target.setFocus(Qt.FocusReason.OtherFocusReason)
            return True
        return False

    def _sidebar_fallback_candidates(self, *, exclude_share: bool = False) -> list[QWidget | None]:
        cands: list[QWidget | None] = []
        if not exclude_share:
            cands.append(self._share_btn)
            cands.append(self._switch_share_btn)
        cands.extend(self._source_rows[k] for k in self._source_order if k in self._source_rows)
        cands.extend(self._member_rows[k] for k in self._member_order if k in self._member_rows)
        cands.extend((self._remove_btn, self._add_btn, self._about_btn))
        return cands

    @staticmethod
    def _chain_tab_order(widgets: Sequence[QWidget | None]) -> None:
        ordered = [w for w in widgets if w is not None]
        for prev, curr in zip(ordered, ordered[1:], strict=False):
            if prev is not curr:
                QWidget.setTabOrder(prev, curr)

    def _sync_rail_tab_order(self) -> None:
        self._chain_tab_order(
            [*(btn._btn for btn in self._rail_buttons), self._add_btn, self._about_btn]
        )

    def _sync_sidebar_tab_order(self) -> None:
        widgets: list[QWidget | None] = [self._remove_btn]
        widgets.extend(self._source_rows[k] for k in self._source_order if k in self._source_rows)
        widgets.extend(
            self._member_rows[k].action_btn
            for k in self._member_order
            if k in self._member_rows and self._member_rows[k].action_btn is not None
        )
        widgets.append(self._share_warn_action_btn)
        widgets.append(self._switch_share_btn)
        widgets.append(self._share_btn)
        self._chain_tab_order(widgets)

    def _on_rail_button_clicked(self, btn: ChannelRailButton) -> None:
        try:
            idx = self._rail_buttons.index(btn)
        except ValueError:
            return
        # 非互斥按钮组下保持与当前活跃频道一致的选中态，避免保留焦点链 Tab 顺序时出现多选
        for i, rail_btn in enumerate(self._rail_buttons):
            expected = i == self._active_idx
            if rail_btn._btn.isChecked() != expected:
                rail_btn._btn.setChecked(expected)
        self.sig_select_channel.emit(idx)

    # ------------------------- 内部控件事件 -------------------------

    def _on_share_clicked(self) -> None:
        if self._share_pending:
            return
        self.sig_toggle_share.emit(not self._share_enabled)

    def _on_switch_share_clicked(self) -> None:
        if self._share_pending or not self._share_enabled:
            return
        self.sig_switch_share_source.emit()

    def _on_share_warn_action_clicked(self) -> None:
        if self._share_pending:
            return
        if self._share_enabled:
            self.sig_switch_share_source.emit()
        else:
            self.sig_toggle_share.emit(True)

    def _on_member_share_requested(self, member_id: str) -> None:
        """为单个成员的「请他共享」按钮施加短冷却，防止连续点击触发邀请刷屏。"""
        now = time.monotonic()
        key = (self._active_idx, member_id)
        expiry = self._member_request_cooldowns.get(key, 0.0)
        if now < expiry:
            return
        self._member_request_cooldowns[key] = now + max(0.0, float(self._member_request_cooldown_s))
        btn = self._member_request_buttons.get(member_id)
        if btn is not None:
            candidates: list[QWidget | None] = []
            if member_id in self._member_order:
                idx = self._member_order.index(member_id)
                candidates.extend(
                    self._member_rows[k]
                    for k in self._member_order[idx + 1 :]
                    if k in self._member_rows
                )
                candidates.extend(
                    self._member_rows[k]
                    for k in reversed(self._member_order[:idx])
                    if k in self._member_rows
                )
            candidates.extend(self._sidebar_fallback_candidates())
            self._relocate_focus_if_within(btn, candidates)
            mrow = self._member_rows.get(member_id)
            if mrow is not None and mrow.action_btn is btn:
                mrow.set_action_state("已邀请…", enabled=False)
            else:
                btn.setText("已邀请…")
                btn.setEnabled(False)
        self._schedule_member_cooldown_timer()
        self.sig_request_member_share.emit(member_id)

    def _schedule_member_cooldown_timer(self) -> None:
        now = time.monotonic()
        remaining = [exp - now for exp in self._member_request_cooldowns.values() if exp > now]
        if not remaining:
            self._member_cooldown_timer.stop()
            return
        delay_ms = max(20, int(min(remaining) * 1000.0) + 10)
        self._member_cooldown_timer.start(delay_ms)

    def _refresh_member_request_cooldowns(self) -> None:
        now = time.monotonic()
        expired_keys = [k for k, exp in self._member_request_cooldowns.items() if exp <= now]
        for key in expired_keys:
            self._member_request_cooldowns.pop(key, None)
            ch_idx, member_id = key
            if ch_idx == self._active_idx:
                btn = self._member_request_buttons.get(member_id)
                if btn is not None:
                    mrow = self._member_rows.get(member_id)
                    if mrow is not None and mrow.action_btn is btn:
                        mrow.set_action_state("请他共享", enabled=True)
                    else:
                        btn.setText("请他共享")
                        btn.setEnabled(True)
        self._schedule_member_cooldown_timer()

    def _on_width_slider(self, value: int) -> None:
        self._width_val.setText("%d px" % value)
        self._highlight_preset(value)
        self.sig_width_changed.emit(value)

    def _on_alpha_slider(self, value: int) -> None:
        self._alpha_val.setText("%d%%" % value)
        self.sig_alpha_changed.emit(value / 100.0)

    def _on_volume_slider(self, value: int) -> None:
        self._volume_val.setText("%d%%" % value)
        self.sig_audio_volume_changed.emit(value / 100.0)

    def _on_hotkey_apply_requested(self, action: str, key_str: str) -> None:
        text = (key_str or "").strip()
        if text == self._hotkey_values.get(action, ""):
            row = self._hotkey_rows.get(action)
            if row is not None:
                if self.hotkey_validation_banner.target_widget() is row.edit:
                    self.hotkey_validation_banner.clear_message()
                row.set_saved_value(text)
            return
        self.sig_hotkey_changed.emit(action, text)

    def _on_hotkey_reverted(self, action: str) -> None:
        row = self._hotkey_rows.get(action)
        if row is None:
            return
        if self.hotkey_validation_banner.target_widget() is row.edit:
            self.hotkey_validation_banner.clear_message()
            # ValidationBanner.clear_message() 会回写其缓存的旧描述，
            # 需由 HotkeyInputRow 按当前基础提示与系统热键冲突态重新合成。
            row.set_validation_error("")
        saved = row.saved_value() or "未绑定"
        revert_msg = "已还原「%s」热键为 %s" % (row.action_title, saved)
        # 目标设为整行控件而非 row.edit，避免覆盖输入框的三层无障碍描述（WCAG 2.2 SC 4.1.3）
        get_announcer().announce(row, revert_msg, urgency="polite")

    def show_hotkey_error(
        self,
        action: str,
        message: str,
        *,
        focus_target: bool = True,
    ) -> None:
        """在热键卡片内联展示校验错误，保留用户输入并同步三层无障碍描述。"""
        row = self._hotkey_rows.get(action)
        target = row.edit if row is not None else None
        prev_target = self.hotkey_validation_banner.target_widget()
        self.hotkey_validation_banner.show_error(
            message,
            target=target,
            focus_target=focus_target,
            announce=True,
        )
        if prev_target is not None and prev_target is not target:
            for prev_row in self._hotkey_rows.values():
                if prev_row.edit is prev_target:
                    prev_row.set_validation_error("")
                    break
        if row is not None:
            # 复用 ValidationBanner 格式化后的文本重新合成三层 accessibleDescription，
            # 防止基础用法提示与系统热键冲突层被单层错误文本覆盖。
            row.set_validation_error(self.hotkey_validation_banner.text())

    def show_hotkey_success(self, action: str, message: str) -> None:
        """在热键卡片内联展示保存确认提示并清除该行错误态。"""
        row = self._hotkey_rows.get(action)
        prev_target = self.hotkey_validation_banner.target_widget()
        self.hotkey_validation_banner.show_success(
            message,
            target=row.edit if row is not None else None,
            announce=True,
        )
        for candidate in self._hotkey_rows.values():
            if candidate is row or candidate.edit is prev_target:
                candidate.set_validation_error("")

    def clear_hotkey_validation(self) -> None:
        """清空热键校验横幅与所有行的校验错误态。"""
        self.hotkey_validation_banner.clear_message()
        for row in self._hotkey_rows.values():
            row.set_validation_error("")

    def _on_preset_button_clicked(self, key: str) -> None:
        # 重复点击当前已选预设时保持其选中态，避免非互斥按钮组本地反选
        for preset_key, btn in self._preset_buttons.items():
            active = preset_key == key
            if btn.isChecked() != active:
                btn.setChecked(active)
        self.sig_preset_clicked.emit(key)

    def _highlight_preset(self, width: int) -> None:
        for key, btn in self._preset_buttons.items():
            target_w = LAYOUT_PRESETS[key][1]
            active = abs(width - target_w) <= 6
            if btn.isChecked() != active:
                btn.setChecked(active)

    # ------------------------- 外部数据绑定 -------------------------

    @staticmethod
    def _reorder_layout_widgets(
        layout: QVBoxLayout,
        widgets: Sequence[QWidget],
        alignment: Qt.AlignmentFlag | None = None,
    ) -> None:
        """按目标顺序原地重排垂直布局中的控件，避免无谓重建导致焦点丢失。"""
        for idx, widget in enumerate(widgets):
            cur_idx = layout.indexOf(widget)
            if cur_idx != idx:
                if cur_idx != -1:
                    layout.removeWidget(widget)
                if alignment is None:
                    layout.insertWidget(idx, widget)
                else:
                    layout.insertWidget(idx, widget, alignment=alignment)

    def _retire_stale_widgets(
        self,
        layout: QVBoxLayout,
        stale_widgets: Sequence[_WidgetT],
        new_widgets: Sequence[QWidget],
        index_of_stale: Callable[[_WidgetT], int],
        fallbacks: Sequence[QWidget | None],
    ) -> None:
        """将待淘汰控件内的焦点迁移至相邻兄弟或兜底控件，再从布局移除并销毁。"""
        if not stale_widgets:
            return
        focused_old_idx: int | None = None
        for stale_widget in stale_widgets:
            if self._is_focus_within(stale_widget):
                try:
                    focused_old_idx = index_of_stale(stale_widget)
                except ValueError:
                    focused_old_idx = 0
                break
        if focused_old_idx is not None:
            candidates: list[QWidget | None] = [
                *new_widgets[focused_old_idx:],
                *reversed(new_widgets[:focused_old_idx]),
                *fallbacks,
            ]
            self._relocate_focus_if_within(stale_widgets, candidates)
        for stale_widget in stale_widgets:
            _remove_and_delete(layout, stale_widget)

    def _ensure_rail_stretch(self) -> None:
        count = self._rail_box.count()
        if count > 0:
            last_item = self._rail_box.itemAt(count - 1)
            if last_item is not None and last_item.spacerItem() is not None:
                return
        self._rail_box.addStretch(1)

    def _clear_sidebar_rows(self) -> None:
        for row in self._source_rows.values():
            _remove_and_delete(self._sources_box, row)
        self._source_rows.clear()
        self._source_order.clear()
        for mrow in self._member_rows.values():
            _remove_and_delete(self._members_box, mrow)
        self._member_rows.clear()
        self._member_order.clear()
        self._member_request_buttons.clear()
        if self._members_empty_label is not None:
            _remove_and_delete(self._members_box, self._members_empty_label)
            self._members_empty_label = None

    def set_channels(self, snapshots: list[ChannelSnapshot], active_idx: int) -> None:
        self._active_idx = max(0, min(active_idx, max(0, len(snapshots) - 1)))

        has_any = bool(snapshots)
        if not has_any:
            losing: list[QWidget] = [
                *self._rail_buttons,
                *self._source_rows.values(),
                *self._member_rows.values(),
                self._remove_btn,
                self._share_btn,
                self._switch_share_btn,
                self._switch_account_btn,
                self.auth_banner,
                self.kick_banner,
                self.tls_banner,
                self.reconnect_banner,
                self._stage_page,
            ]
            had_losing_focus = any(self._is_focus_within(w) for w in losing)
            self._stage_stack.setCurrentIndex(0)
            if had_losing_focus:
                target = self._pick_focus_target(
                    [self._empty_cta_btn, self._add_btn],
                    exclude=set(losing),
                )
                if target is not None:
                    target.setFocus(Qt.FocusReason.OtherFocusReason)
            for stale_btn in self._rail_buttons:
                _remove_and_delete(self._rail_box, stale_btn)
            self._rail_buttons.clear()
            self._rail_keys.clear()
            self._ensure_rail_stretch()
            self._sync_rail_tab_order()
            self._remove_btn.setEnabled(False)
            self._share_btn.setEnabled(False)
            self._switch_share_btn.setEnabled(False)
            self._switch_share_btn.setVisible(False)
            self._share_status_row.setVisible(False)
            self.set_share_warning("")
            self._last_share_state = None
            self._room_title.setText("未加入房间")
            self._last_announced_status_key = None
            self.auth_banner.hide_banner()
            self.kick_banner.hide_banner()
            self.tls_banner.hide_banner()
            self.reconnect_banner.hide_banner()
            if not self._switch_account_btn.isHidden():
                self._switch_account_btn.setVisible(False)
            self._clear_sidebar_rows()
            return

        keys = [(snap.name, snap.addr) for snap in snapshots]
        if keys == self._rail_keys and len(self._rail_buttons) == len(snapshots):
            for i, (btn, snap) in enumerate(zip(self._rail_buttons, snapshots, strict=True)):
                auth_req = snap.auth_pending or snap.status == "auth"
                tip_status = channel_status_label(snap.status, auth_required=auth_req)
                tip = "%s\n%s · %s" % (snap.name, snap.addr, tip_status)
                btn.set_state(
                    snap.status,
                    active=(i == self._active_idx),
                    tooltip=tip,
                    auth_required=auth_req,
                )
        else:
            existing_by_key: dict[tuple[str, str], list[ChannelRailButton]] = {}
            for old_key, old_btn in zip(self._rail_keys, self._rail_buttons, strict=True):
                existing_by_key.setdefault(old_key, []).append(old_btn)

            new_buttons: list[ChannelRailButton] = []
            for i, snap in enumerate(snapshots):
                key = (snap.name, snap.addr)
                auth_req = snap.auth_pending or snap.status == "auth"
                tip_status = channel_status_label(snap.status, auth_required=auth_req)
                tip = "%s\n%s · %s" % (snap.name, snap.addr, tip_status)
                pool = existing_by_key.get(key)
                if pool:
                    btn = pool.pop(0)
                    btn.set_state(
                        snap.status,
                        active=(i == self._active_idx),
                        tooltip=tip,
                        auth_required=auth_req,
                    )
                else:
                    btn = ChannelRailButton(
                        snap.name,
                        tooltip=tip,
                        status=snap.status,
                        active=(i == self._active_idx),
                        auth_required=auth_req,
                        parent=self,
                    )
                    btn.clicked.connect(lambda b=btn: self._on_rail_button_clicked(b))
                new_buttons.append(btn)

            stale_buttons: list[ChannelRailButton] = []
            for leftover in existing_by_key.values():
                stale_buttons.extend(leftover)

            self._reorder_layout_widgets(
                self._rail_box,
                new_buttons,
                alignment=Qt.AlignmentFlag.AlignHCenter,
            )

            if stale_buttons:
                self._retire_stale_widgets(
                    self._rail_box,
                    stale_buttons,
                    new_buttons,
                    self._rail_buttons.index,
                    [self._add_btn],
                )

            self._ensure_rail_stretch()
            self._rail_buttons = new_buttons
            self._rail_keys = keys
            self._sync_rail_tab_order()
            self._sync_rail_width()

        self._stage_stack.setCurrentIndex(1)
        self._remove_btn.setEnabled(True)

        cur = snapshots[self._active_idx]
        self._chan_title.setText(cur.name)
        self._chan_addr.setText(cur.addr)
        tone_map = {
            "receiving": "online",
            "connecting": "busy",
            "auth": "error",
            "kicked": "error",
            "tls_blocked": "busy",
            "disconnected": "offline",
        }
        is_kicked = cur.kicked or cur.status == "kicked"
        is_tls_blocked = (not is_kicked) and cur.status == "tls_blocked"
        st_txt = channel_status_label(cur.status)
        st_tone = tone_map.get(cur.status, "neutral")
        if is_kicked:
            st_txt = "账号已撤销" if cur.kick_code == "account_revoked" else "已被移出"
            st_tone = "error"
        elif is_tls_blocked:
            if cur.tls_reason == "pin_mismatch":
                st_txt = "证书已变更"
                st_tone = "busy"
            elif cur.tls_reason == "tofu_rejected":
                st_txt = "证书未信任"
                st_tone = "busy"
            elif cur.tls_reason == "invalid_pin":
                st_txt = "固定指纹无效"
                st_tone = "error"
            else:
                st_txt = "证书校验失败"
                st_tone = "error"
        elif cur.auth_msg:
            st_txt = cur.auth_msg
            st_tone = "error"
        self._badge_status.setText(st_txt)
        self._badge_status.set_tone(st_tone)

        needs_auth = (
            (not is_kicked)
            and (not is_tls_blocked)
            and (cur.auth_pending or cur.status == "auth" or bool(cur.auth_msg))
        )
        if is_kicked:
            if not self.auth_banner.isHidden():
                self._relocate_focus_if_within(
                    self.auth_banner,
                    [self.kick_banner.reconnect_btn, *self._sidebar_fallback_candidates()],
                )
            self.auth_banner.hide_banner()
            if not self.tls_banner.isHidden():
                self._relocate_focus_if_within(
                    self.tls_banner,
                    [self.kick_banner.reconnect_btn, *self._sidebar_fallback_candidates()],
                )
            self.tls_banner.hide_banner()
            if not self.reconnect_banner.isHidden():
                self._relocate_focus_if_within(
                    self.reconnect_banner,
                    [self.kick_banner.reconnect_btn, *self._sidebar_fallback_candidates()],
                )
            self.reconnect_banner.hide_banner()
            self.kick_banner.show_kicked(cur.name, cur.kick_reason, code=cur.kick_code)
            if not self._switch_account_btn.isHidden():
                self._relocate_focus_if_within(
                    self._switch_account_btn,
                    [self.kick_banner.reconnect_btn, *self._sidebar_fallback_candidates()],
                )
                self._switch_account_btn.setVisible(False)
        elif is_tls_blocked:
            tls_focus_targets = [self.tls_banner.action_btn, *self._sidebar_fallback_candidates()]
            if not self.kick_banner.isHidden():
                self._relocate_focus_if_within(self.kick_banner, tls_focus_targets)
            self.kick_banner.hide_banner()
            if not self.auth_banner.isHidden():
                self._relocate_focus_if_within(self.auth_banner, tls_focus_targets)
            self.auth_banner.hide_banner()
            if not self.reconnect_banner.isHidden():
                self._relocate_focus_if_within(self.reconnect_banner, tls_focus_targets)
            self.reconnect_banner.hide_banner()
            self.tls_banner.show_tls_blocked(
                cur.name,
                cur.tls_reason,
                cur.tls_error,
                has_peer_fp=bool(cur.observed_peer_fp),
            )
            if not self._switch_account_btn.isHidden():
                self._relocate_focus_if_within(self._switch_account_btn, tls_focus_targets)
                self._switch_account_btn.setVisible(False)
        elif needs_auth:
            if not self.kick_banner.isHidden():
                self._relocate_focus_if_within(
                    self.kick_banner,
                    [self.auth_banner.retry_btn, *self._sidebar_fallback_candidates()],
                )
            self.kick_banner.hide_banner()
            if not self.tls_banner.isHidden():
                self._relocate_focus_if_within(
                    self.tls_banner,
                    [self.auth_banner.retry_btn, *self._sidebar_fallback_candidates()],
                )
            self.tls_banner.hide_banner()
            banner_msg = cur.auth_error or cur.auth_msg or "该频道需要登录后观看"
            self.auth_banner.show_auth(cur.name, banner_msg)
            if not self.reconnect_banner.isHidden():
                self._relocate_focus_if_within(
                    self.reconnect_banner,
                    [self.auth_banner.retry_btn, *self._sidebar_fallback_candidates()],
                )
            self.reconnect_banner.hide_banner()
            if not self._switch_account_btn.isHidden():
                self._relocate_focus_if_within(
                    self._switch_account_btn,
                    [self.auth_banner.retry_btn, *self._sidebar_fallback_candidates()],
                )
                self._switch_account_btn.setVisible(False)
        else:
            if not self.kick_banner.isHidden():
                self._relocate_focus_if_within(
                    self.kick_banner,
                    self._sidebar_fallback_candidates(),
                )
            self.kick_banner.hide_banner()
            if not self.tls_banner.isHidden():
                self._relocate_focus_if_within(
                    self.tls_banner,
                    self._sidebar_fallback_candidates(),
                )
            self.tls_banner.hide_banner()
            if not self.auth_banner.isHidden():
                self._relocate_focus_if_within(
                    self.auth_banner,
                    self._sidebar_fallback_candidates(),
                )
            self.auth_banner.hide_banner()
            if cur.status == "disconnected":
                remaining_s = (
                    max(0, math.ceil(cur.reconnect_at - time.monotonic()))
                    if cur.reconnect_at > 0.0
                    else 0
                )
                self.reconnect_banner.show_disconnect(
                    cur.name,
                    cur.disconnect_reason,
                    remaining_s,
                )
            else:
                if not self.reconnect_banner.isHidden():
                    self._relocate_focus_if_within(
                        self.reconnect_banner,
                        self._sidebar_fallback_candidates(),
                    )
                self.reconnect_banner.hide_banner()
            can_switch = bool(cur.username) or cur.has_saved_auth or cur.status == "receiving"
            if self._switch_account_btn.isHidden() == can_switch:
                if not can_switch:
                    self._relocate_focus_if_within(
                        self._switch_account_btn,
                        self._sidebar_fallback_candidates(),
                    )
                self._switch_account_btn.setVisible(can_switch)
            if can_switch:
                tip = (
                    "当前账号：%s，点击清除保存凭据并切换账号" % cur.username
                    if cur.username
                    else "清除保存的频道凭据并切换账号"
                )
                safe_tip = plain_tooltip(tip)
                if safe_tip != self._switch_account_btn.toolTip():
                    self._switch_account_btn.setToolTip(safe_tip)

        status_key = (st_tone, st_txt)
        if status_key != self._last_announced_status_key:
            self._last_announced_status_key = status_key
            if st_tone == "error":
                get_announcer().announce(
                    self._badge_status,
                    "%s：%s" % (cur.name, st_txt),
                    urgency="assertive",
                )
            elif cur.status == "disconnected":
                get_announcer().announce(
                    self._badge_status,
                    "%s：%s" % (cur.name, st_txt),
                    urgency="polite",
                )

        if cur.fps > 0:
            lat_s = "%.0fms" % cur.latency_ms if cur.latency_ms > 0 else "—"
            p95_s = " (P95 %.0f)" % cur.latency_p95 if cur.latency_p95 > 0 else ""
            self._badge_metrics.setText("%.0f fps · %s%s" % (cur.fps, lat_s, p95_s))
            self._badge_metrics.set_tone("busy" if cur.backlog_ms >= 200 else "online")
        else:
            self._badge_metrics.setText("等待画面")
            self._badge_metrics.set_tone("neutral")

        self._badge_codec.setText(cur.codec_name or "—")
        self._badge_codec.set_tone(
            "accent" if cur.codec_name and cur.codec_name != "—" else "neutral"
        )
        can_share = cur.status == "receiving"
        if not self._share_pending:
            self.set_share_state(
                cur.sharing,
                source_label=cur.share_source_label,
                quality_label=cur.share_quality_label,
                demand_active=cur.share_demand_active,
                connected=can_share,
            )
        else:
            self._share_channel_connected = can_share
            self._share_btn.setEnabled(False)
            self._switch_share_btn.setEnabled(False)
            self._share_warn_action_btn.setEnabled(False)

    def set_room(
        self,
        room_name: str,
        members: list[RoomMember],
        watch_source: str,
        *,
        host_label: str = "房主画面",
        connected: bool = True,
    ) -> None:
        self._room_title.setText(room_name or "小队房间")

        # 1. 按 source_id 原地协调画面源行，避免非破坏性刷新丢焦点
        source_specs: list[tuple[str, str, str, bool, bool]] = [
            ("local", host_label, "默认主视角", watch_source == "local", bool(connected))
        ]
        seen_source_ids: set[str] = {"local"}
        for m in members:
            if m.sharing and not m.is_self and m.id not in seen_source_ids:
                seen_source_ids.add(m.id)
                detail = "画面静默" if m.stale else "实时共享中"
                source_specs.append(
                    (m.id, m.name or m.id, detail, watch_source == m.id, not m.stale)
                )

        new_source_keys = [spec[0] for spec in source_specs]
        new_source_set = set(new_source_keys)
        stale_source_keys = [k for k in self._source_order if k not in new_source_set]
        stale_source_rows = [
            self._source_rows[k] for k in stale_source_keys if k in self._source_rows
        ]

        new_source_rows: list[SourceRow] = []
        for source_id, title, detail, active, live in source_specs:
            existing_row = self._source_rows.get(source_id)
            if existing_row is not None:
                existing_row.set_state(title, detail, active=active, live=live)
                row = existing_row
            else:
                row = SourceRow(
                    source_id,
                    title,
                    detail,
                    active=active,
                    live=live,
                    parent=self,
                )
                row.selected.connect(self.sig_select_source.emit)
                self._source_rows[source_id] = row
            new_source_rows.append(row)

        sources_order_changed = new_source_keys != self._source_order
        if sources_order_changed:
            self._reorder_layout_widgets(self._sources_box, new_source_rows)

        if stale_source_rows:
            self._retire_stale_widgets(
                self._sources_box,
                stale_source_rows,
                new_source_rows,
                lambda row: self._source_order.index(row.source_id),
                [
                    *(self._member_rows[k] for k in self._member_order if k in self._member_rows),
                    self._share_btn,
                    self._remove_btn,
                    self._add_btn,
                ],
            )
            for key in stale_source_keys:
                self._source_rows.pop(key, None)

        self._source_order = new_source_keys

        # 2. 按 member_id 原地协调成员行与操作按钮
        if not members:
            stale_member_rows = [
                self._member_rows[k] for k in self._member_order if k in self._member_rows
            ]
            if stale_member_rows:
                self._relocate_focus_if_within(
                    stale_member_rows,
                    [
                        *reversed(new_source_rows),
                        self._share_btn,
                        self._remove_btn,
                        self._add_btn,
                    ],
                )
                for mrow in stale_member_rows:
                    _remove_and_delete(self._members_box, mrow)
            self._member_rows.clear()
            self._member_order.clear()
            self._member_request_buttons.clear()
            if self._members_empty_label is None:
                empty_m = plain_label("房间暂无其他在线队友", self, role="hint")
                empty_m.setContentsMargins(8, 4, 8, 4)
                self._members_box.addWidget(empty_m)
                self._members_empty_label = empty_m
            if sources_order_changed or stale_member_rows:
                self._sync_sidebar_tab_order()
            return

        if self._members_empty_label is not None:
            _remove_and_delete(self._members_box, self._members_empty_label)
            self._members_empty_label = None

        now = time.monotonic()
        dedup_members: list[RoomMember] = []
        seen_member_ids: set[str] = set()
        for m in members:
            if m.id not in seen_member_ids:
                seen_member_ids.add(m.id)
                dedup_members.append(m)

        name_map = {m.id: (m.name or m.addr or m.id) for m in dedup_members}
        member_specs: list[_MemberRowSpec] = []
        for m in dedup_members:
            raw_name = m.name or m.addr or m.id
            tag = "（我）" if (m.is_self and raw_name != "我") else ""
            if m.sharing:
                state = "busy" if m.stale else "online"
                sub = "共享中 · 画面静默" if m.stale else "正在共享屏幕"
            else:
                state = "online"
                if m.watching == "none":
                    sub = "待机中"
                else:
                    watch_label = (
                        "房主" if m.watching == "local" else name_map.get(m.watching, m.watching)
                    )
                    sub = "观看 %s" % watch_label
            action_text = ""
            on_action: Callable[[str], None] | None = None
            action_enabled = True
            is_request_btn = False
            if not m.is_self:
                if m.sharing:
                    self._member_request_cooldowns.pop((self._active_idx, m.id), None)
                    action_text = "观看"
                    on_action = self.sig_select_source.emit
                else:
                    is_request_btn = True
                    cooldown_exp = self._member_request_cooldowns.get((self._active_idx, m.id), 0.0)
                    if now < cooldown_exp:
                        action_text = "已邀请…"
                        action_enabled = False
                    else:
                        self._member_request_cooldowns.pop((self._active_idx, m.id), None)
                        action_text = "请他共享"
                    on_action = self._on_member_share_requested
            member_specs.append(
                _MemberRowSpec(
                    member_id=m.id,
                    display_name="%s%s" % (raw_name, tag),
                    state=state,
                    sub=sub,
                    action_text=action_text,
                    on_action=on_action,
                    action_enabled=action_enabled,
                    is_request_btn=is_request_btn,
                )
            )

        new_member_keys = [spec.member_id for spec in member_specs]
        new_member_set = set(new_member_keys)
        stale_member_keys = [k for k in self._member_order if k not in new_member_set]
        stale_member_rows = [
            self._member_rows[k] for k in stale_member_keys if k in self._member_rows
        ]

        # 先创建新增成员行并按目标顺序排布，确保迁移焦点时新兄弟控件已可见
        new_member_rows: list[MemberRow] = []
        created_member_ids: set[str] = set()
        for spec in member_specs:
            existing_mrow = self._member_rows.get(spec.member_id)
            if existing_mrow is None:
                mrow = MemberRow(
                    spec.member_id,
                    spec.display_name,
                    spec.state,
                    spec.sub,
                    action_text=spec.action_text,
                    on_action=spec.on_action,
                    action_enabled=spec.action_enabled,
                    parent=self,
                )
                self._member_rows[spec.member_id] = mrow
                created_member_ids.add(spec.member_id)
            else:
                mrow = existing_mrow
            new_member_rows.append(mrow)

        members_order_changed = new_member_keys != self._member_order
        if members_order_changed:
            self._reorder_layout_widgets(self._members_box, new_member_rows)

        # 再原地更新已有成员行；若当前聚焦的操作按钮即将禁用或隐藏，先迁移焦点
        action_btn_structure_changed = bool(created_member_ids)
        for idx, spec in enumerate(member_specs):
            if spec.member_id in created_member_ids:
                continue
            mrow = self._member_rows[spec.member_id]
            had_btn = mrow.action_btn is not None
            will_have_enabled_action = (
                bool(spec.action_text) and spec.on_action is not None and spec.action_enabled
            )
            if not will_have_enabled_action and self._is_focus_within(mrow):
                sib_candidates: list[QWidget | None] = [
                    *new_member_rows[idx + 1 :],
                    *reversed(new_member_rows[:idx]),
                    self._share_btn,
                    *reversed(new_source_rows),
                    self._remove_btn,
                    self._add_btn,
                ]
                self._relocate_focus_if_within(mrow, sib_candidates)
            mrow.set_state(
                spec.display_name,
                spec.state,
                spec.sub,
                action_text=spec.action_text,
                on_action=spec.on_action,
                action_enabled=spec.action_enabled,
            )
            if not had_btn and mrow.action_btn is not None:
                action_btn_structure_changed = True

        if stale_member_rows:
            self._retire_stale_widgets(
                self._members_box,
                stale_member_rows,
                new_member_rows,
                lambda row: self._member_order.index(row.member_id),
                [
                    self._share_btn,
                    *reversed(new_source_rows),
                    self._remove_btn,
                    self._add_btn,
                ],
            )
            for key in stale_member_keys:
                self._member_rows.pop(key, None)

        self._member_request_buttons.clear()
        for spec in member_specs:
            mrow = self._member_rows[spec.member_id]
            if spec.is_request_btn and mrow.action_btn is not None:
                self._member_request_buttons[spec.member_id] = mrow.action_btn

        self._member_order = new_member_keys
        if sources_order_changed or members_order_changed or action_btn_structure_changed:
            self._sync_sidebar_tab_order()

    def set_share_warning(self, message: str, *, severity: str = "warn") -> None:
        """在侧栏共享控制坞内联展示或清除窗口状态警告（最小化/离屏/关闭/无效）。"""
        msg = str(message or "").strip()
        sev = "error" if severity == "error" else "warn"
        key = (msg, sev) if msg else ("", "")
        if key == self._last_share_warning:
            return
        self._last_share_warning = key
        if not msg:
            if not self._share_warn_box.isHidden():
                self._relocate_focus_if_within(
                    self._share_warn_box,
                    [
                        self._switch_share_btn,
                        self._share_btn,
                        *self._sidebar_fallback_candidates(exclude_share=True),
                    ],
                )
            self._share_warn_box.setVisible(False)
            self._share_warn_lbl.setText("")
            self._share_warn_box.setAccessibleName("")
            return

        if sev == "error":
            bg, fg, prefix = T.TONE_ERROR_BG, T.STATUS_ERROR, "✕ "
        else:
            bg, fg, prefix = T.TONE_BUSY_BG, T.STATUS_BUSY, "⚠ "
        self._share_warn_box.setStyleSheet(
            f'QFrame[role="share-warn"] {{ background-color: {bg}; '
            f"border: 1px solid {fg}; border-radius: {T.RADIUS_SM}px; }}"
        )
        self._share_warn_lbl.setStyleSheet(
            f"color: {fg}; font-size: {T.FS_SMALL}px; background: transparent;"
        )
        self._share_warn_lbl.setText(prefix + msg)
        self._share_warn_box.setAccessibleName(msg)
        self._share_warn_action_btn.setEnabled(
            not self._share_pending and self._share_channel_connected
        )
        self._share_warn_box.setVisible(True)

    def set_share_state(
        self,
        enabled: bool,
        *,
        pending: bool = False,
        source_label: str = "",
        quality_label: str = "",
        demand_active: bool = True,
        switching: bool = False,
        connected: bool | None = None,
    ) -> None:
        enabled_flag = bool(enabled)
        pending_flag = bool(pending)
        switching_flag = bool(switching) and pending_flag
        src_text = str(source_label or "").strip()
        qual_text = str(quality_label or "").strip()
        demand_flag = bool(demand_active)
        connected_flag = self._share_channel_connected if connected is None else bool(connected)
        state_key = (
            enabled_flag,
            pending_flag,
            switching_flag,
            src_text,
            qual_text,
            demand_flag,
            connected_flag,
        )
        if state_key == self._last_share_state:
            return
        first_apply = self._last_share_state is None
        prev_variant = self._share_btn.property("variant")
        self._last_share_state = state_key
        self._share_pending = pending_flag
        self._share_channel_connected = connected_flag
        if pending_flag:
            self._relocate_focus_if_within(
                [self._share_btn, self._switch_share_btn, self._share_warn_action_btn],
                self._sidebar_fallback_candidates(exclude_share=True),
            )
            self._share_btn.setEnabled(False)
            self._switch_share_btn.setEnabled(False)
            self._share_warn_action_btn.setEnabled(False)
            if switching_flag:
                self._share_status_row.setVisible(True)
                self._switch_share_btn.setVisible(True)
                self._share_btn.setText("正在切换共享源…")
                self._share_hint.setText("正在切换共享采集源，请稍候…")
            elif enabled_flag:
                self._share_status_row.setVisible(False)
                self._switch_share_btn.setVisible(False)
                self._share_btn.setText("正在开启共享…")
                self._share_hint.setText("正在与服务端确认共享能力，请稍候…")
            else:
                self._share_status_row.setVisible(False)
                self._share_btn.setText("正在停止共享…")
                self._share_hint.setText("正在停止本机屏幕共享…")
            self._share_btn.setToolTip("")
            self._share_hint.setToolTip("")
            self._share_btn.setProperty("variant", "ghost")
        else:
            self._share_enabled = enabled_flag
            if self._share_enabled:
                self._share_btn.setEnabled(True)
                self._share_warn_action_btn.setEnabled(True)
                self._share_status_row.setVisible(True)
                self._share_quality_lbl.setText(qual_text)
                self._share_quality_lbl.setVisible(bool(qual_text))
                self._share_btn.setText("停止共享")
                self._share_btn.setProperty("variant", "danger")
                self._share_btn.setToolTip("")
                self._switch_share_btn.setVisible(True)
                self._switch_share_btn.setEnabled(True)
                demand_text = "队友观看中" if demand_flag else "无人观看（已暂停上传）"
                display_src = (src_text[:39] + "…") if len(src_text) > 40 else src_text
                if display_src and qual_text:
                    hint_text = "共享中：%s\n%s · %s" % (display_src, qual_text, demand_text)
                    tip_text = "共享中：%s\n%s · %s" % (src_text, qual_text, demand_text)
                elif display_src:
                    hint_text = "共享中：%s\n%s" % (display_src, demand_text)
                    tip_text = "共享中：%s\n%s" % (src_text, demand_text)
                elif qual_text:
                    hint_text = "正在共享 · %s\n%s" % (qual_text, demand_text)
                    tip_text = hint_text
                else:
                    hint_text = "正在向当前房间推送你的桌面画面\n%s" % demand_text
                    tip_text = hint_text
                self._share_hint.setText(hint_text)
                self._share_hint.setToolTip(plain_tooltip(tip_text))
            else:
                if not connected_flag:
                    self._relocate_focus_if_within(
                        [self._share_btn, self._switch_share_btn, self._share_warn_action_btn],
                        self._sidebar_fallback_candidates(exclude_share=True),
                    )
                elif not self._switch_share_btn.isHidden():
                    self._relocate_focus_if_within(
                        self._switch_share_btn,
                        [self._share_btn, *self._sidebar_fallback_candidates(exclude_share=True)],
                    )
                self._share_status_row.setVisible(False)
                self._share_quality_lbl.setText("")
                self._switch_share_btn.setVisible(False)
                self._switch_share_btn.setEnabled(False)
                self._share_btn.setEnabled(connected_flag)
                self._share_warn_action_btn.setEnabled(connected_flag)
                self._share_btn.setText("共享我的屏幕")
                self._share_btn.setProperty("variant", "primary")
                if connected_flag:
                    self._share_btn.setToolTip("")
                    self._share_hint.setText("开启后房间内队友可直接切到你的视角")
                else:
                    self._share_btn.setToolTip("频道连接成功后可开启共享")
                    self._share_hint.setText("频道连接成功后可开启共享")
                self._share_hint.setToolTip("")
        if first_apply or self._share_btn.property("variant") != prev_variant:
            self._share_btn.style().unpolish(self._share_btn)
            self._share_btn.style().polish(self._share_btn)

    def set_preview_frame(self, frame_bgr: FrameBGR | None, placeholder: str = "") -> None:
        if frame_bgr is not None:
            self.preview_canvas.set_frame(frame_bgr)
        elif placeholder:
            self.preview_canvas.set_placeholder(placeholder)

    def set_preview_image(self, image: QImage | None, placeholder: str = "") -> None:
        if image is not None:
            self.preview_canvas.set_image(image)
        elif placeholder:
            self.preview_canvas.set_placeholder(placeholder)

    def set_width_value(self, width: int) -> None:
        self._width_slider.blockSignals(True)
        self._width_slider.setValue(max(WIDTH_MIN, min(WIDTH_MAX, int(width))))
        self._width_slider.blockSignals(False)
        self._width_val.setText("%d px" % width)
        self._highlight_preset(width)

    def set_alpha_value(self, alpha: float) -> None:
        pct = max(
            int(round(ALPHA_MIN * 100)), min(int(round(ALPHA_MAX * 100)), int(round(alpha * 100)))
        )
        self._alpha_slider.blockSignals(True)
        self._alpha_slider.setValue(pct)
        self._alpha_slider.blockSignals(False)
        self._alpha_val.setText("%d%%" % pct)

    def set_audio_muted_value(self, muted: bool) -> None:
        self._chk_mute.blockSignals(True)
        self._chk_mute.setChecked(bool(muted))
        self._chk_mute.blockSignals(False)

    def set_audio_volume_value(self, volume: float) -> None:
        pct = max(0, min(100, int(round(float(volume) * 100))))
        self._volume_slider.blockSignals(True)
        self._volume_slider.setValue(pct)
        self._volume_slider.blockSignals(False)
        self._volume_val.setText("%d%%" % pct)

    def set_click_through_value(self, enabled: bool) -> None:
        self._chk_ct.blockSignals(True)
        self._chk_ct.setChecked(bool(enabled))
        self._chk_ct.blockSignals(False)

    def set_overlay_visible_value(self, visible: bool) -> None:
        self._chk_overlay_vis.blockSignals(True)
        self._chk_overlay_vis.setChecked(bool(visible))
        self._chk_overlay_vis.blockSignals(False)

    def set_panel_topmost_value(self, enabled: bool) -> None:
        self._chk_top.blockSignals(True)
        self._chk_top.setChecked(bool(enabled))
        self._chk_top.blockSignals(False)

    def set_hotkey_bindings(
        self,
        bindings: dict[str, str],
        *,
        preserve_dirty_except: str | None = None,
    ) -> None:
        """更新全局热键输入行与交互卡片中的快捷键文案。"""
        merged = dict(DEFAULT_HOTKEY_BINDINGS)
        for act, val in bindings.items():
            if act in merged and isinstance(val, str):
                merged[act] = val.strip()
        self._hotkey_values = merged
        for act, row in self._hotkey_rows.items():
            val = merged.get(act, "")
            if (
                preserve_dirty_except is not None
                and act != preserve_dirty_except
                and row.is_dirty()
            ):
                row.update_saved_reference(val)
            else:
                row.set_saved_value(val)

        def _fmt(act: str) -> str:
            return merged.get(act) or "未绑定"

        ct_key = _fmt("toggle_click_through")
        ov_key = _fmt("toggle_overlay")
        panel_key = _fmt("toggle_panel")
        stage_key = _fmt("toggle_stage_fullscreen")
        share_key = _fmt("toggle_share")
        self._chk_ct.setText("悬浮窗鼠标穿透（%s）" % ct_key)
        self._chk_overlay_vis.setText("显示悬浮窗（%s）" % ov_key)
        self._toggle_panel_btn.setToolTip(
            plain_tooltip("隐藏控制面板（对应悬浮窗「面板」按钮 / %s）" % panel_key)
        )
        self._hk_hint.setText(
            "全局热键：%s / %s 切频道 · %s / %s 切视角 · %s 切换穿透 · %s 显隐面板 · %s 显隐悬浮窗 · %s 独立舞台全屏 · %s 启停共享"
            % (
                _fmt("prev_channel"),
                _fmt("next_channel"),
                _fmt("prev_source"),
                _fmt("next_source"),
                ct_key,
                panel_key,
                ov_key,
                stage_key,
                share_key,
            )
        )

    def set_diag_export_busy(self, busy: bool) -> None:
        """在诊断包导出期间禁用导出菜单项，防止重复触发。"""
        in_flight = bool(busy)
        self._act_export_diag.setEnabled(not in_flight)
        self._act_export_diag.setText("正在导出诊断包…" if in_flight else "导出诊断包 (.zip)…")

    def set_status(self, msg: str, *, error: bool = False, announce: bool = True) -> None:
        self._status_bar_label.set_message(msg, error=error, announce=announce)

    def set_hotkey_conflicts(self, failed: list[str]) -> None:
        """设置或清除全局热键冲突常驻内联提示与每行徽章/无障碍描述同步。"""
        self.hotkey_banner.set_conflicts(failed)
        failed_set = {item.strip() for item in failed if item and item.strip()}
        for act, row in self._hotkey_rows.items():
            cur_label = self._hotkey_values.get(act, "")
            has_conflict = bool(cur_label) and cur_label in failed_set
            row.set_conflict(has_conflict, hotkey_label=cur_label, notify=True)

    def set_update_available(self, version: str) -> None:
        raw = version.strip()
        if not raw:
            self._update_btn.setVisible(False)
            return
        if raw == "新版本":
            self._update_btn.setText("新版本")
        else:
            norm = raw.lstrip("vV")
            self._update_btn.setText(("新版本 v%s" % norm) if norm else "新版本")
        self._update_btn.setVisible(True)

    def add_share_invite(
        self,
        invite_id: str,
        requester: str,
        channel_name: str,
        on_accept: Callable[[], None],
        on_decline: Callable[[], None],
    ) -> None:
        """在控制台内镜像一条待处理的屏幕共享邀请，供纯键盘用户响应。"""
        self.invite_banner.add_invite(invite_id, requester, channel_name, on_accept, on_decline)

    def dismiss_share_invite(self, invite_id: str) -> None:
        """移除已由悬浮通知或横幅处理完毕的共享邀请。"""
        self.invite_banner.dismiss_invite(invite_id)

    def clear_share_invites(self) -> None:
        """清空所有待处理共享邀请横幅。"""
        self.invite_banner.clear_invites()
