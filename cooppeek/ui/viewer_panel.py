# -*- coding: utf-8 -*-
"""观看端控制台（KOOK/Discord 精修三栏）：左频道轨 + 中间小队与源列表 + 右侧实时舞台与布局控制。"""

from __future__ import annotations

import time
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QImage, QResizeEvent
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLineEdit,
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
    IconButton,
    MemberRow,
    PillBadge,
    SectionCard,
    ShareInviteBanner,
    SourceRow,
    StatusBarMessage,
    ToggleSwitch,
    VideoCanvas,
    bind_accessible_label,
    get_announcer,
    plain_label,
)
from cooppeek.viewer.channel import ChannelSnapshot
from cooppeek.viewer.controller import ALPHA_MAX, ALPHA_MIN, LAYOUT_PRESETS, WIDTH_MAX, WIDTH_MIN
from cooppeek.viewer.hotkeys import DEFAULT_HOTKEY_BINDINGS, HOTKEY_ACTION_LABELS, HOTKEY_SPECS


def _clear_layout(lay: QVBoxLayout) -> None:
    while lay.count():
        item = lay.takeAt(0)
        if item is None:
            continue
        w = item.widget()
        if w is not None:
            w.deleteLater()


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
    sig_width_changed = Signal(int)
    sig_alpha_changed = Signal(float)
    sig_preset_clicked = Signal(str)
    sig_click_through_toggled = Signal(bool)
    sig_panel_topmost_toggled = Signal(bool)
    sig_toggle_panel = Signal()
    sig_overlay_visible_toggled = Signal(bool)
    sig_snap_overlay_corner = Signal(str)
    sig_nudge_overlay_pos = Signal(int, int)
    sig_reset_overlay_pos = Signal()
    sig_hotkey_changed = Signal(str, str)
    sig_hotkeys_reset = Signal()
    sig_open_about = Signal()
    sig_copy_diag = Signal()
    sig_open_update = Signal()
    sig_retry_auth = Signal()
    sig_switch_account = Signal()
    sig_hidden_to_tray = Signal()
    sig_closing = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(T.VIEWER_PANEL_MIN_W, T.VIEWER_PANEL_MIN_H)
        self.resize(940, 610)

        self._active_idx = 0
        self._channel_count = 0
        self._share_enabled = False
        self._share_pending = False
        self._last_share_state: tuple[bool, bool] | None = None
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
        self._hotkey_inputs: dict[str, QLineEdit] = {}
        self._hotkey_conflict_badges: dict[str, PillBadge] = {}
        self._hotkey_values: dict[str, str] = dict(DEFAULT_HOTKEY_BINDINGS)
        self._rail_buttons: list[ChannelRailButton] = []
        self._rail_keys: list[tuple[str, str]] = []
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
        rail.setFixedWidth(T.ICON_RAIL_W)
        rail_lay = QVBoxLayout(rail)
        rail_lay.setContentsMargins(0, 12, 0, 12)
        rail_lay.setSpacing(8)

        brand = plain_label("CP", rail)
        brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand.setFixedSize(38, 38)
        brand.setStyleSheet(
            f"background-color: {T.ACCENT_MUTED}; color: {T.ACCENT_TEXT}; "
            f"border: 1px solid {T.BORDER_FOCUS}; border-radius: 12px; "
            f"font-weight: 800; font-size: {T.FS_HEADING}px;"
        )
        rail_lay.addWidget(brand, alignment=Qt.AlignmentFlag.AlignHCenter)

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

        add_btn = IconButton(
            "+",
            "加入房间 / 添加频道",
            variant="rail-icon",
            fixed_size=(38, 38),
            parent=rail,
        )
        add_btn.clicked.connect(self.sig_add_channel.emit)
        rail_lay.addWidget(add_btn, alignment=Qt.AlignmentFlag.AlignHCenter)

        about_btn = IconButton(
            "?",
            "关于 CoopPeek",
            variant="ghost",
            fixed_size=(34, 30),
            parent=rail,
        )
        about_btn.clicked.connect(self.sig_open_about.emit)
        rail_lay.addWidget(about_btn, alignment=Qt.AlignmentFlag.AlignHCenter)

        body.addWidget(rail)

        # ==================== 2. 中间小队与源侧栏 ====================
        sidebar = QFrame(self)
        sidebar.setProperty("role", "sidebar")
        sidebar.setFixedWidth(T.SIDEBAR_W)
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
        sb_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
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
        dock_lay.setContentsMargins(12, 10, 12, 10)
        dock_lay.setSpacing(6)
        self._share_btn = QPushButton("共享我的屏幕", dock)
        self._share_btn.setProperty("variant", "primary")
        self._share_btn.setMinimumHeight(34)
        self._share_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._share_btn.clicked.connect(self._on_share_clicked)
        dock_lay.addWidget(self._share_btn)
        self._share_hint = plain_label(
            "开启后房间内队友可直接切到你的视角",
            dock,
            role="hint",
            word_wrap=True,
        )
        dock_lay.addWidget(self._share_hint)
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

        # 3A: 空态引导页
        empty_page = QWidget(self)
        el = QVBoxLayout(empty_page)
        el.setContentsMargins(36, 36, 36, 36)
        el.addStretch(1)
        el.addWidget(
            EmptyStateCard(
                "还没有加入任何开黑频道",
                "让房主点击「复制 CP3 邀请码」，粘贴邀请码或输入地址即可在游戏里同屏看到队友视角。",
                "粘贴邀请码 / 加入房间",
                self.sig_add_channel.emit,
                secondary_text="查看关于与快捷键",
                on_secondary=self.sig_open_about.emit,
                parent=empty_page,
            ),
            alignment=Qt.AlignmentFlag.AlignHCenter,
        )
        el.addStretch(1)
        self._stage_stack.addWidget(empty_page)

        # 3B: 活跃频道主舞台
        stage_page = QWidget(self)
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

        diag_btn = QPushButton("复制诊断", topbar)
        diag_btn.setProperty("variant", "ghost")
        diag_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        diag_btn.clicked.connect(self.sig_copy_diag.emit)
        tb_head_row.addWidget(diag_btn)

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
        self.preview_canvas = VideoCanvas(
            placeholder="连接成功后此处实时预览队友画面",
            keep_aspect=True,
            rounded=True,
            parent=preview_card,
        )
        self.preview_canvas.setMinimumHeight(210)
        self.preview_canvas.setMaximumHeight(280)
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
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self.sig_preset_clicked.emit(k))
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
            "全局热键：Ctrl+Alt+←/→ 切频道 · ↑/↓ 切视角 · X 切换穿透 · P 显隐面板 · O 显隐悬浮窗",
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
            "输入修饰键与按键（如 Ctrl+Shift+F9）后回车生效，与其他软件冲突时会自动标红",
            parent=content_inner,
        )
        for _hk_id, _mods, _vk, default_label, action in HOTKEY_SPECS:
            row_lay = QHBoxLayout()
            row_lay.setSpacing(8)
            action_title = HOTKEY_ACTION_LABELS.get(action, action)
            edit = QLineEdit(default_label, hk_card)
            edit.setPlaceholderText(default_label)
            edit.setMinimumWidth(140)
            edit.editingFinished.connect(lambda act=action: self._on_hotkey_edit_finished(act))
            lbl = bind_accessible_label(
                action_title,
                edit,
                description="全局热键：%s，输入如 Ctrl+Alt+X 后按回车应用" % action_title,
                parent=hk_card,
            )
            lbl.setMinimumWidth(96)
            conflict_badge = PillBadge("冲突", tone="error", show_tone_marker=True, parent=hk_card)
            conflict_badge.setVisible(False)
            row_lay.addWidget(lbl)
            row_lay.addWidget(edit, 1)
            row_lay.addWidget(conflict_badge)
            hk_card.body.addLayout(row_lay)
            self._hotkey_inputs[action] = edit
            self._hotkey_conflict_badges[action] = conflict_badge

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
        sbar.setFixedHeight(30)
        sb_foot = QHBoxLayout(sbar)
        sb_foot.setContentsMargins(14, 0, 14, 0)
        self._status_bar_label = StatusBarMessage("就绪", parent=sbar)
        sb_foot.addWidget(self._status_bar_label, 1)
        root.addWidget(sbar)

        self.set_channels([], 0)
        self._sync_responsive_layout(self.width())

    # ------------------------- 响应式布局与关闭行为 -------------------------

    def _sync_responsive_layout(self, width: int) -> None:
        """在紧凑窗口宽度下平滑收窄中间侧栏并切换单列卡片/双行顶栏，保证 640px 宽度不溢出、控件可读。"""
        if width >= T.VIEWER_COMPACT_BREAKPOINT:
            target_sb_w = T.SIDEBAR_W
        elif width <= T.VIEWER_PANEL_MIN_W:
            target_sb_w = T.SIDEBAR_W_COMPACT
        else:
            span = max(1, T.VIEWER_COMPACT_BREAKPOINT - T.VIEWER_PANEL_MIN_W)
            ratio = (width - T.VIEWER_PANEL_MIN_W) / float(span)
            target_sb_w = int(
                round(T.SIDEBAR_W_COMPACT + (T.SIDEBAR_W - T.SIDEBAR_W_COMPACT) * ratio)
            )
        if self._sidebar.width() != target_sb_w:
            self._sidebar.setFixedWidth(target_sb_w)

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

    # ------------------------- 内部控件事件 -------------------------

    def _on_share_clicked(self) -> None:
        if self._share_pending:
            return
        self.sig_toggle_share.emit(not self._share_enabled)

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

    def _on_hotkey_edit_finished(self, action: str) -> None:
        edit = self._hotkey_inputs.get(action)
        if edit is None:
            return
        text = edit.text().strip()
        if text == self._hotkey_values.get(action, ""):
            return
        self.sig_hotkey_changed.emit(action, text)

    def _highlight_preset(self, width: int) -> None:
        for key, btn in self._preset_buttons.items():
            target_w = LAYOUT_PRESETS[key][1]
            active = abs(width - target_w) <= 6
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    # ------------------------- 外部数据绑定 -------------------------

    def set_channels(self, snapshots: list[ChannelSnapshot], active_idx: int) -> None:
        self._channel_count = len(snapshots)
        self._active_idx = max(0, min(active_idx, max(0, len(snapshots) - 1)))

        keys = [(snap.name, snap.addr) for snap in snapshots]
        if keys != self._rail_keys or len(self._rail_buttons) != len(snapshots):
            _clear_layout(self._rail_box)
            self._rail_buttons.clear()
            for i, snap in enumerate(snapshots):
                auth_req = snap.auth_pending or snap.status == "auth"
                tip_status = "需要登录" if auth_req else snap.status
                tip = "%s\n%s · %s" % (snap.name, snap.addr, tip_status)
                btn = ChannelRailButton(
                    snap.name,
                    tooltip=tip,
                    status=snap.status,
                    active=(i == self._active_idx),
                    auth_required=auth_req,
                    parent=self,
                )
                btn.clicked.connect(lambda idx=i: self.sig_select_channel.emit(idx))
                self._rail_box.addWidget(btn, alignment=Qt.AlignmentFlag.AlignHCenter)
                self._rail_buttons.append(btn)
            self._rail_box.addStretch(1)
            self._rail_keys = keys
        else:
            for i, (btn, snap) in enumerate(zip(self._rail_buttons, snapshots, strict=True)):
                auth_req = snap.auth_pending or snap.status == "auth"
                tip_status = "需要登录" if auth_req else snap.status
                tip = "%s\n%s · %s" % (snap.name, snap.addr, tip_status)
                btn.set_state(
                    snap.status,
                    active=(i == self._active_idx),
                    tooltip=tip,
                    auth_required=auth_req,
                )

        has_any = bool(snapshots)
        self._stage_stack.setCurrentIndex(1 if has_any else 0)
        self._remove_btn.setEnabled(has_any)
        self._share_btn.setEnabled(has_any and not self._share_pending)
        if not has_any:
            self._room_title.setText("未加入房间")
            self._last_announced_status_key = None
            self.auth_banner.hide_banner()
            if not self._switch_account_btn.isHidden():
                self._switch_account_btn.setVisible(False)
            _clear_layout(self._sources_box)
            _clear_layout(self._members_box)
            return

        cur = snapshots[self._active_idx]
        self._chan_title.setText(cur.name)
        self._chan_addr.setText(cur.addr)
        status_map = {
            "receiving": ("在线接收中", "online"),
            "connecting": ("正在连接", "busy"),
            "auth": ("需要登录", "error"),
            "disconnected": ("已断开", "offline"),
        }
        st_txt, st_tone = status_map.get(cur.status, (cur.status, "neutral"))
        if cur.auth_msg:
            st_txt = cur.auth_msg
            st_tone = "error"
        self._badge_status.setText(st_txt)
        self._badge_status.set_tone(st_tone)

        needs_auth = cur.auth_pending or cur.status == "auth" or bool(cur.auth_msg)
        if needs_auth:
            banner_msg = cur.auth_error or cur.auth_msg or "该频道需要登录后观看"
            self.auth_banner.show_auth(cur.name, banner_msg)
            if not self._switch_account_btn.isHidden():
                self._switch_account_btn.setVisible(False)
        else:
            self.auth_banner.hide_banner()
            can_switch = bool(cur.username) or cur.has_saved_auth or cur.status == "receiving"
            if self._switch_account_btn.isHidden() == can_switch:
                self._switch_account_btn.setVisible(can_switch)
            if can_switch:
                tip = (
                    "当前账号：%s，点击清除保存凭据并切换账号" % cur.username
                    if cur.username
                    else "清除保存的频道凭据并切换账号"
                )
                if tip != self._switch_account_btn.toolTip():
                    self._switch_account_btn.setToolTip(tip)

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
        if not self._share_pending:
            self.set_share_state(cur.sharing)

    def set_room(
        self,
        room_name: str,
        members: list[RoomMember],
        watch_source: str,
        *,
        host_label: str = "房主画面",
    ) -> None:
        self._room_title.setText(room_name or "小队房间")

        _clear_layout(self._sources_box)
        local_row = SourceRow(
            "local",
            host_label,
            "默认主视角",
            active=(watch_source == "local"),
            live=True,
            parent=self,
        )
        local_row.selected.connect(self.sig_select_source.emit)
        self._sources_box.addWidget(local_row)

        for m in members:
            if m.sharing and not m.is_self:
                detail = "画面静默" if m.stale else "实时共享中"
                row = SourceRow(
                    m.id,
                    m.name or m.id,
                    detail,
                    active=(watch_source == m.id),
                    live=not m.stale,
                    parent=self,
                )
                row.selected.connect(self.sig_select_source.emit)
                self._sources_box.addWidget(row)

        _clear_layout(self._members_box)
        self._member_request_buttons.clear()
        if not members:
            empty_m = plain_label("房间暂无其他在线队友", self, role="hint")
            empty_m.setContentsMargins(8, 4, 8, 4)
            self._members_box.addWidget(empty_m)
            return

        now = time.monotonic()
        name_map = {m.id: (m.name or m.addr or m.id) for m in members}
        for m in members:
            raw_name = m.name or m.addr or m.id
            tag = "（我）" if (m.is_self and raw_name != "我") else ""
            if m.sharing:
                state = "busy" if m.stale else "online"
                sub = "共享中 · 画面静默" if m.stale else "正在共享屏幕"
            else:
                state = "online"
                watch_label = (
                    "房主" if m.watching == "local" else name_map.get(m.watching, m.watching)
                )
                sub = "观看 %s" % watch_label
            action_text = ""
            on_action = None
            action_enabled = True
            if not m.is_self:
                if m.sharing:
                    self._member_request_cooldowns.pop((self._active_idx, m.id), None)
                    action_text = "观看"
                    on_action = self.sig_select_source.emit
                else:
                    cooldown_exp = self._member_request_cooldowns.get((self._active_idx, m.id), 0.0)
                    if now < cooldown_exp:
                        action_text = "已邀请…"
                        action_enabled = False
                    else:
                        self._member_request_cooldowns.pop((self._active_idx, m.id), None)
                        action_text = "请他共享"
                    on_action = self._on_member_share_requested
            mrow = MemberRow(
                m.id,
                "%s%s" % (raw_name, tag),
                state,
                sub,
                action_text=action_text,
                on_action=on_action,
                action_enabled=action_enabled,
                parent=self,
            )
            if not m.is_self and not m.sharing and mrow.action_btn is not None:
                self._member_request_buttons[m.id] = mrow.action_btn
            self._members_box.addWidget(mrow)

    def set_share_busy(self, busy: bool) -> None:
        """在共享启停后台执行期间禁用按钮，防止重复点击。"""
        self._share_pending = bool(busy)
        self._share_btn.setEnabled(not self._share_pending)

    def set_share_state(self, enabled: bool, *, pending: bool = False) -> None:
        enabled_flag = bool(enabled)
        pending_flag = bool(pending)
        state_key = (enabled_flag, pending_flag)
        if state_key == self._last_share_state:
            return
        self._last_share_state = state_key
        self._share_pending = pending_flag
        if pending_flag:
            self._share_btn.setEnabled(False)
            if enabled_flag:
                self._share_btn.setText("正在开启共享…")
                self._share_hint.setText("正在与服务端确认共享能力，请稍候…")
            else:
                self._share_btn.setText("正在停止共享…")
                self._share_hint.setText("正在停止本机屏幕共享…")
            self._share_btn.setProperty("variant", "ghost")
        else:
            self._share_enabled = enabled_flag
            self._share_btn.setEnabled(True)
            if self._share_enabled:
                self._share_btn.setText("停止共享我的屏幕")
                self._share_btn.setProperty("variant", "danger")
                self._share_hint.setText("正在向当前房间推送你的桌面画面")
            else:
                self._share_btn.setText("共享我的屏幕")
                self._share_btn.setProperty("variant", "primary")
                self._share_hint.setText("开启后房间内队友可直接切到你的视角")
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

    def set_hotkey_bindings(self, bindings: dict[str, str]) -> None:
        """更新全局热键输入框与交互卡片中的快捷键文案。"""
        merged = dict(DEFAULT_HOTKEY_BINDINGS)
        for act, val in bindings.items():
            if act in merged and isinstance(val, str) and val.strip():
                merged[act] = val.strip()
        self._hotkey_values = merged
        for act, edit in self._hotkey_inputs.items():
            val = merged.get(act, DEFAULT_HOTKEY_BINDINGS.get(act, ""))
            edit.blockSignals(True)
            edit.setText(val)
            edit.blockSignals(False)
        ct_key = merged.get("toggle_click_through", "Ctrl+Alt+X")
        ov_key = merged.get("toggle_overlay", "Ctrl+Alt+O")
        panel_key = merged.get("toggle_panel", "Ctrl+Alt+P")
        self._chk_ct.setText("悬浮窗鼠标穿透（%s）" % ct_key)
        self._chk_overlay_vis.setText("显示悬浮窗（%s）" % ov_key)
        self._toggle_panel_btn.setToolTip("隐藏控制面板（对应悬浮窗「面板」按钮 / %s）" % panel_key)
        self._hk_hint.setText(
            "全局热键：%s / %s 切频道 · %s / %s 切视角 · %s 切换穿透 · %s 显隐面板 · %s 显隐悬浮窗"
            % (
                merged.get("prev_channel", "Ctrl+Alt+←"),
                merged.get("next_channel", "Ctrl+Alt+→"),
                merged.get("prev_source", "Ctrl+Alt+↑"),
                merged.get("next_source", "Ctrl+Alt+↓"),
                ct_key,
                panel_key,
                ov_key,
            )
        )

    def set_status(self, msg: str, *, error: bool = False) -> None:
        self._status_bar_label.set_message(msg, error=error)

    def set_hotkey_conflicts(self, failed: list[str]) -> None:
        """设置或清除全局热键冲突常驻内联提示（不受状态栏后续消息影响）。"""
        self.hotkey_banner.set_conflicts(failed)
        failed_set = {item.strip() for item in failed if item and item.strip()}
        for act, badge in self._hotkey_conflict_badges.items():
            cur_label = self._hotkey_values.get(act, DEFAULT_HOTKEY_BINDINGS.get(act, ""))
            badge.setVisible(cur_label in failed_set)

    def set_update_available(self, version: str) -> None:
        if version:
            self._update_btn.setText("新版本 v%s" % version)
            self._update_btn.setVisible(True)
        else:
            self._update_btn.setVisible(False)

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
