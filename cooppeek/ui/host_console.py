# -*- coding: utf-8 -*-
"""共享端 PySide6 控制台：直接绑定 HostRuntime，零 Tkinter 适配层，支持实时遥测与邀请码复制。"""

from __future__ import annotations

import concurrent.futures
import copy
import logging
import os
import threading
from collections.abc import Callable, Sequence
from typing import Any, cast

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QResizeEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QButtonGroup,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from cooppeek.core.config import (
    cfg_section,
    decrypt_frp_token,
    ensure_cfg_section,
    register_policy,
    safe_float,
    safe_int,
    save_config,
    store_frp_token,
)
from cooppeek.core.constants import APP_NAME, APP_VERSION
from cooppeek.core.diag import build_report_text, build_report_zip
from cooppeek.core.logging import BoundedLogQueueHandler, get_logger
from cooppeek.core.paths import logs_dir
from cooppeek.core.update import (
    FAQ_URL,
    PANEL_URL,
    RELEASES_URL,
    ReleaseInfo,
    check_release,
    extract_url,
    hint_headline,
    open_url,
    start_background_check,
)
from cooppeek.core.update import (
    enabled as update_check_enabled,
)
from cooppeek.core.win32 import format_addr, parse_addr
from cooppeek.host.frp import sanitize_secret
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import (
    detect_lan_ipv4,
    detect_lan_ipv4_list,
    is_loopback_addr,
    is_loopback_host,
    is_private_lan_addr,
    listen_target,
    normalize_connection_mode,
)
from cooppeek.media.capture import list_monitor_rects
from cooppeek.media.codec import normalize_encoder_sel
from cooppeek.media.windows import WindowInfo, list_capturable_windows
from cooppeek.protocol.invite import InviteError, make_invite, parse_frpc_config
from cooppeek.protocol.messages import QualityFeedback, feedback_is_stuck
from cooppeek.protocol.tls import format_fingerprint
from cooppeek.ui import tokens as T
from cooppeek.ui.dialogs import AboutDialog, AccountsDialog
from cooppeek.ui.share_picker import SHARE_RESOLUTION_PRESETS
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.viewer_app import ensure_qt_app, load_app_icon
from cooppeek.ui.widgets import (
    ClientMetricRow,
    CollapsibleSection,
    LabeledField,
    PillBadge,
    SectionCard,
    StatusBarMessage,
    StatusDot,
    ToggleSwitch,
    bind_accessible_label,
    confirm_plain_question,
    get_announcer,
    plain_label,
    plain_tooltip,
)

_MAX_LOG_LINES = 400
_LOG_FMT = logging.Formatter("%(asctime)s %(levelname)-5s %(message)s", "%H:%M:%S")
_SERVER_DETECT_LAN_IPV4 = detect_lan_ipv4
_ENCODER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("auto", "自动选择（推荐，硬件优先）"),
    ("nvenc", "NVIDIA 显卡硬件加速（低占用）"),
    ("qsv", "Intel 核显硬件加速（低占用）"),
    ("amf", "AMD 显卡硬件加速（低占用）"),
    ("hevc", "高压缩硬件编码（更省带宽）"),
    ("x264", "处理器软件编码（通用兼容）"),
    ("jpeg", "逐帧兼容模式（无视频编码）"),
)
_CAPTURE_BACKEND_OPTIONS: tuple[tuple[str, str], ...] = (
    ("dxgi", "硬件加速捕获（推荐，低延迟）"),
    ("mss", "通用兼容捕获（遇到黑屏时切换）"),
)
_REG_POLICY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("closed", "仅房主手动添加队友（推荐）"),
    ("bootstrap", "允许第一位队友自助注册后自动锁定"),
    ("open", "允许任意队友自助注册加入"),
)
_NET_PILL_MAX_CHARS = 22
_VIEWER_WARN_RTT_MS = 150.0
_VIEWER_WARN_BACKLOG_MS = 120.0
_VIEWER_WARN_DROP_PCT = 1.0
_VIEWER_ERR_DROPPED_FRAMES = 10


def _format_viewer_health(
    drops: int,
    fb: QualityFeedback | None,
) -> tuple[str, bool, str, str]:
    """根据服务端丢帧数与观看端 QualityFeedback 生成状态文案、健康标记、徽章色调与悬浮详情。"""
    stuck = feedback_is_stuck(fb)
    rtt_ms = fb.rtt_ms if fb is not None else None
    backlog_ms = fb.backlog_ms if fb is not None else None
    drop_pct = fb.drop_pct if fb is not None else None

    if stuck:
        tone = "error"
        if drops > 0:
            qual = "卡顿 · 丢帧 %d" % drops
        elif drop_pct is not None and drop_pct >= _VIEWER_WARN_DROP_PCT:
            qual = "卡顿 · 丢包 %.0f%%" % drop_pct
        elif backlog_ms is not None and backlog_ms > 0.0:
            qual = "卡顿 · 积压 %.0fms" % backlog_ms
        else:
            qual = "播放卡顿"
    elif drops >= _VIEWER_ERR_DROPPED_FRAMES:
        tone = "error"
        qual = "严重丢帧 %d" % drops
    elif drops > 0:
        tone = "busy"
        qual = "丢帧 %d" % drops
    elif drop_pct is not None and drop_pct >= _VIEWER_WARN_DROP_PCT:
        tone = "busy"
        qual = "丢包 %.1f%%" % drop_pct
    elif backlog_ms is not None and backlog_ms >= _VIEWER_WARN_BACKLOG_MS:
        tone = "busy"
        qual = "积压 %.0fms" % backlog_ms
    elif rtt_ms is not None and rtt_ms >= _VIEWER_WARN_RTT_MS:
        tone = "busy"
        qual = "延迟 %.0fms" % rtt_ms
    else:
        tone = "online"
        qual = "正常"

    tip_lines: list[str] = ["服务端丢帧：%d" % drops]
    if fb is not None:
        if rtt_ms is not None:
            tip_lines.append("往返延迟 (RTT)：%.0f ms" % rtt_ms)
        if backlog_ms is not None:
            tip_lines.append("解码积压：%.0f ms" % backlog_ms)
        if drop_pct is not None:
            tip_lines.append("观看端丢帧率：%.1f%%" % drop_pct)
        if fb.fps is not None:
            tip_lines.append("观看帧率：%.1f fps" % fb.fps)
        if fb.decode_ms is not None:
            tip_lines.append("解码耗时：%.1f ms" % fb.decode_ms)
        if stuck:
            tip_lines.append("状态：播放卡顿（积压或丢帧率超过阈值）")
    return qual, tone == "online", tone, "\n".join(tip_lines)


def _format_uptime(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return "%ds" % sec
    if sec < 3600:
        return "%dm" % (sec // 60)
    return "%dh%dm" % (sec // 3600, (sec % 3600) // 60)


def _format_rate(kbps: float) -> str:
    if kbps >= 1024.0:
        return "%.1f MB/s" % (kbps / 1024.0)
    return "%.0f KB/s" % kbps


def _format_mb(mb: float) -> str:
    if mb >= 1024.0:
        return "%.2f GB" % (mb / 1024.0)
    return "%.1f MB" % mb


class HostConsoleWindow(QWidget):
    """KOOK/Discord 风格共享端控制台（五页导航 + 顶部遥测栏 + 底部有界日志）。"""

    sig_frp_toggle_done = Signal(bool, str, bool)
    sig_config_save_done = Signal(bool, str, str)
    sig_lan_ip_detected = Signal(object)
    sig_rebind_done = Signal(str, int, bool, str, object)
    sig_diag_export_done = Signal(bool, str, str)
    sig_kick_done = Signal(str, str, bool, str)
    sig_kick_all_done = Signal(int, str)
    sig_server_lifecycle_done = Signal(str, bool, str, object)
    sig_manual_update_done = Signal(object, object)
    sig_hidden_to_tray = Signal()

    def __init__(
        self,
        runtime: HostRuntime | None = None,
        *,
        monitors: list[str] | None = None,
        windows: list[WindowInfo] | None = None,
        enable_tray: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.setWindowTitle("%s 共享端 · v%s" % (APP_NAME, APP_VERSION))
        self.setMinimumSize(T.HOST_CONSOLE_MIN_W, T.HOST_CONSOLE_MIN_H)
        self.resize(960, 680)

        self._update_url = ""
        self._nav_buttons: list[QPushButton] = []
        self._responsive_rows: list[QBoxLayout] = []
        self._compact_mode: bool | None = None
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self._client_rows: list[ClientMetricRow] = []
        self._client_rows_by_key: dict[tuple[str, str, str, int], ClientMetricRow] = {}
        self._client_row_order: list[tuple[str, str, str, int]] = []
        self._client_labels: dict[str, str] = {}
        self._kicking_members: set[str] = set()
        self._kick_all_in_flight = False
        self._log_handler: BoundedLogQueueHandler | None = None
        self._monitors = monitors if monitors is not None else self._probe_monitors()
        self._windows: list[WindowInfo] = (
            list(windows) if windows is not None else self._probe_windows()
        )
        self._last_capture_window_status = ""
        self._last_server_status: tuple[str, str] | None = None
        self._last_net_status: tuple[str, str, str] | None = None
        self._last_frp_running: bool | None = None
        self._loading_forms = False
        self._syncing_public_addr = False
        self._detected_lan_ip: str | None = None
        self._detected_lan_ips: list[str] = []
        self._warn_banner_source = ""
        self._pending_frp_local_port: int | None = None
        self._shutting_down = False
        self._quitting = False
        self._hide_to_tray_enabled = False
        self._force_close = False
        self._tray_notice_shown = False
        self._tray: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._act_toggle_window: QAction | None = None
        self._act_toggle_pause: QAction | None = None
        self._act_toggle_server: QAction | None = None
        self._act_restart_server: QAction | None = None
        self._act_quit: QAction | None = None
        is_paused_fn = getattr(runtime, "is_local_paused", None)
        self._local_paused = bool(is_paused_fn()) if callable(is_paused_fn) else False
        self._server_running = bool(
            runtime is not None and getattr(runtime, "_server", None) is not None
        )
        self._server_has_error = bool(
            runtime is not None and getattr(runtime, "startup_error", None)
        )
        self._srv_lifecycle_in_flight = False
        self._frp_toggle_in_flight = False
        self._diag_export_in_flight = False
        self._update_check_in_flight = False
        self._lan_probe_in_flight = False
        self._pending_fill_lan = False
        self._pending_fill_lan_and_save = False
        self._rebind_in_flight = False
        self._rebind_announce_status = True
        self._rebind_followup: Callable[[], None] | None = None
        self._pending_config_saves = 0
        self._config_io_lock = threading.Lock()
        self._config_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cooppeek-host-cfg",
        )
        self._worker_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="cooppeek-host-ui",
        )
        self.sig_frp_toggle_done.connect(
            self._on_frp_toggle_done, Qt.ConnectionType.QueuedConnection
        )
        self.sig_config_save_done.connect(
            self._on_config_save_done, Qt.ConnectionType.QueuedConnection
        )
        self.sig_lan_ip_detected.connect(
            self._on_lan_ip_detected, Qt.ConnectionType.QueuedConnection
        )
        self.sig_rebind_done.connect(self._on_rebind_done, Qt.ConnectionType.QueuedConnection)
        self.sig_diag_export_done.connect(
            self._on_diag_export_done, Qt.ConnectionType.QueuedConnection
        )
        self.sig_kick_done.connect(self._on_kick_done, Qt.ConnectionType.QueuedConnection)
        self.sig_kick_all_done.connect(self._on_kick_all_done, Qt.ConnectionType.QueuedConnection)
        self.sig_server_lifecycle_done.connect(
            self._on_server_lifecycle_done, Qt.ConnectionType.QueuedConnection
        )
        self.sig_manual_update_done.connect(
            self._on_manual_update_done, Qt.ConnectionType.QueuedConnection
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ==================== 顶部遥测与快捷操作栏 ====================
        topbar = QFrame(self)
        topbar.setProperty("role", "topbar")
        self._topbar_lay = QBoxLayout(QBoxLayout.Direction.LeftToRight, topbar)
        self._topbar_lay.setContentsMargins(16, 10, 16, 10)
        self._topbar_lay.setSpacing(10)

        tb_head = QHBoxLayout()
        tb_head.setContentsMargins(0, 0, 0, 0)
        tb_head.setSpacing(8)
        self._srv_dot = StatusDot("busy", size=8, parent=topbar, accessible_prefix="共享服务")
        self._srv_lbl = plain_label("共享端初始化中…", topbar, role="heading")
        self._srv_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        tb_head.addWidget(self._srv_dot)
        tb_head.addWidget(self._srv_lbl, 1)

        self._update_btn = QPushButton("新版本", topbar)
        self._update_btn.setProperty("variant", "pill")
        self._update_btn.setVisible(False)
        self._update_btn.clicked.connect(self._on_open_update)
        tb_head.addWidget(self._update_btn)

        self._srv_toggle_btn = QPushButton("停止服务", topbar)
        self._srv_toggle_btn.setMinimumHeight(T.MIN_TARGET_SIZE)
        self._srv_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._srv_toggle_btn.setToolTip("停止或启动共享监听服务")
        self._srv_toggle_btn.clicked.connect(self._on_toggle_server)
        tb_head.addWidget(self._srv_toggle_btn)

        self._srv_restart_btn = QPushButton("重启服务", topbar)
        self._srv_restart_btn.setMinimumHeight(T.MIN_TARGET_SIZE)
        self._srv_restart_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._srv_restart_btn.setToolTip("进程内重启共享服务并重载配置与编码器偏好")
        self._srv_restart_btn.clicked.connect(self._on_restart_server)
        tb_head.addWidget(self._srv_restart_btn)

        self._pause_btn = QPushButton("暂停画面", topbar)
        self._pause_btn.setCheckable(True)
        self._pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_btn.setToolTip("暂停或恢复本机画面采集与推流（不断开已连接队友）")
        self._pause_btn.clicked.connect(self._on_toggle_pause)
        tb_head.addWidget(self._pause_btn)

        copy_inv_btn = QPushButton("复制 CP3 邀请码", topbar)
        copy_inv_btn.setProperty("variant", "primary")
        copy_inv_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_inv_btn.clicked.connect(self._on_copy_invite)
        tb_head.addWidget(copy_inv_btn)

        tb_badges = QHBoxLayout()
        tb_badges.setContentsMargins(0, 0, 0, 0)
        tb_badges.setSpacing(8)
        self._perf_pill = PillBadge("0 fps · 0 KB/s", tone="neutral", parent=topbar)
        self._net_pill = PillBadge("未自检", tone="neutral", show_tone_marker=True, parent=topbar)
        self._frp_pill = PillBadge("隧道未启动", tone="neutral", parent=topbar)
        self._tray_pill = PillBadge("托盘保护已开启", tone="online", parent=topbar)
        self._tray_pill.setToolTip("关闭窗口将最小化至系统托盘，保持房间与队友连接在线")
        self._tray_pill.setVisible(False)
        tb_badges.addWidget(self._perf_pill)
        tb_badges.addWidget(self._net_pill)
        tb_badges.addWidget(self._frp_pill)
        tb_badges.addWidget(self._tray_pill)
        self._tb_badges_lay = tb_badges

        self._topbar_lay.addLayout(tb_head, 1)
        self._topbar_lay.addLayout(tb_badges)
        root.addWidget(topbar)

        # ==================== 主体：左导航（紧凑模式下转顶部横条） + 右页面栈 ====================
        self._body_lay = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._body_lay.setContentsMargins(0, 0, 0, 0)
        self._body_lay.setSpacing(0)
        root.addLayout(self._body_lay, 1)

        self._nav_scroll = QScrollArea(self)
        self._nav_scroll.setWidgetResizable(True)
        self._nav_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._nav_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        nav = QFrame(self._nav_scroll)
        nav.setProperty("role", "sidebar")
        self._nav = nav
        self._nav_lay = QBoxLayout(QBoxLayout.Direction.TopToBottom, nav)
        self._nav_lay.setContentsMargins(10, 14, 10, 12)
        self._nav_lay.setSpacing(4)

        self._nav_cap = plain_label("控制台", nav, role="section-cap")
        self._nav_cap.setContentsMargins(8, 0, 0, 4)
        self._nav_lay.addWidget(self._nav_cap)

        for idx, label in enumerate(("概览与房间", "画质与编码", "采集源", "内网穿透", "账户准入")):
            btn = QPushButton(label, nav)
            btn.setProperty("variant", "nav")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(self._make_nav_handler(idx))
            self._nav_group.addButton(btn, idx)
            self._nav_buttons.append(btn)
            self._nav_lay.addWidget(btn)

        self._nav_lay.addStretch(1)

        self._diag_btn = QPushButton("导出诊断包", nav)
        self._diag_btn.setProperty("variant", "ghost")
        self._diag_btn.clicked.connect(self._on_export_diag)
        self._nav_lay.addWidget(self._diag_btn)

        about_btn = QPushButton("关于 CoopPeek", nav)
        about_btn.setProperty("variant", "ghost")
        about_btn.clicked.connect(self._on_open_about)
        self._about_btn = about_btn
        self._nav_lay.addWidget(about_btn)

        self._quit_btn = QPushButton("退出共享端", nav)
        self._quit_btn.setProperty("variant", "ghost")
        self._quit_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._quit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._quit_btn.setToolTip("退出共享端并停止后台共享服务（快捷键 Ctrl+Q）")
        self._quit_btn.setAccessibleName("退出共享端")
        self._quit_btn.setAccessibleDescription("退出共享端并停止后台共享服务，快捷键 Ctrl+Q")
        self._quit_btn.clicked.connect(self.quit_app)
        self._nav_lay.addWidget(self._quit_btn)

        # Windows 上 QKeySequence.StandardKey.Quit 为空，显式绑定窗口级 Ctrl+Q 供键盘用户直接退出
        self._quit_shortcut = QShortcut(QKeySequence("Ctrl+Q"), self)
        self._quit_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._quit_shortcut.activated.connect(self.quit_app)

        self._nav_scroll.setWidget(nav)
        self._body_lay.addWidget(self._nav_scroll)

        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(0)
        self._body_lay.addLayout(right_col, 1)

        self._cert_fp_formatted = ""
        self._stack = QStackedWidget(self)
        self._stack.addWidget(self._build_overview_page())
        self._stack.addWidget(self._build_video_page())
        self._stack.addWidget(self._build_capture_page())
        self._stack.addWidget(self._build_frp_page())
        self._stack.addWidget(self._build_auth_page())
        right_col.addWidget(self._stack, 1)

        # ==================== 底部运行日志抽屉（默认折叠） ====================
        self._log_frame = QFrame(self)
        self._log_frame.setProperty("role", "log-drawer")
        self._log_frame_lay = QVBoxLayout(self._log_frame)
        self._log_frame_lay.setContentsMargins(14, 6, 14, 6)
        self._log_frame_lay.setSpacing(6)

        self._log_view = QPlainTextEdit(self._log_frame)
        self._log_view.setProperty("role", "log")
        self._log_view.setReadOnly(True)
        self._log_view.setTabChangesFocus(True)
        self._log_view.setMaximumBlockCount(_MAX_LOG_LINES)
        self._log_view.ensurePolished()
        log_line_h = max(14, self._log_view.fontMetrics().lineSpacing())
        self._log_view.setMinimumHeight(max(96, log_line_h * 4 + 16))
        self._log_view.setMaximumHeight(max(160, log_line_h * 6 + 16))
        self._log_view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._log_view.setVisible(False)

        lh = QHBoxLayout()
        lh.setSpacing(8)
        self._log_title_lbl = bind_accessible_label(
            "实时日志",
            self._log_view,
            description="查看共享端与隧道的实时运行日志",
            role="section-cap",
            parent=self._log_frame,
        )
        lh.addWidget(self._log_title_lbl)

        self._log_toggle_btn = QPushButton("▸ 展开日志", self._log_frame)
        self._log_toggle_btn.setProperty("variant", "ghost")
        self._log_toggle_btn.setCheckable(True)
        self._log_toggle_btn.setChecked(False)
        self._log_toggle_btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._log_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._log_toggle_btn.setAccessibleName("展开运行日志")
        self._log_toggle_btn.setAccessibleDescription("展开或收起底部运行日志抽屉")
        self._log_toggle_btn.toggled.connect(self._on_toggle_log_drawer)
        lh.addWidget(self._log_toggle_btn)

        lh.addStretch(1)
        self._copy_log_btn = QPushButton("复制日志", self._log_frame)
        self._copy_log_btn.setProperty("variant", "ghost")
        self._copy_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_log_btn.setAccessibleName("复制运行日志")
        self._copy_log_btn.setAccessibleDescription("将当前运行日志内容复制到剪贴板")
        self._copy_log_btn.clicked.connect(self._on_copy_logs)
        lh.addWidget(self._copy_log_btn)
        self._log_frame_lay.addLayout(lh)

        self._log_frame_lay.addWidget(self._log_view)
        right_col.addWidget(self._log_frame)

        # 底部状态条
        sbar = QFrame(self)
        sbar.setProperty("role", "statusbar")
        sbar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        sb_lay = QHBoxLayout(sbar)
        sb_lay.setContentsMargins(14, 4, 14, 4)
        self._status_lbl = StatusBarMessage("就绪", parent=sbar)
        sb_lay.addWidget(self._status_lbl, 1)
        self._status_lbl.ensurePolished()
        sbar.ensurePolished()
        sbar.setMinimumHeight(max(28, sbar.sizeHint().height()))
        root.addWidget(sbar)

        self._select_page(0)
        self._load_config_into_forms()
        if self.runtime is None:
            self._refresh_connection_guidance()
        self._apply_pause_ui_state(self._local_paused, announce=False)
        self._sync_responsive_layout(self.width())

        app_icon = load_app_icon()
        if not app_icon.isNull():
            self.setWindowIcon(app_icon)
        if enable_tray:
            self._setup_tray(app_icon)
        self._sync_server_controls()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._on_poll)
        if self.runtime is not None:
            self._log_handler = BoundedLogQueueHandler()
            get_logger().addHandler(self._log_handler)
            self._poll_timer.start()

    def _effective_text_scale(self) -> float:
        pt = self.font().pointSizeF()
        if pt > 0.0:
            return max(T.TEXT_SCALE_MIN, min(T.TEXT_SCALE_MAX, pt / T.FS_BODY_PT))
        return T.TEXT_SCALE_MIN

    def _sync_responsive_layout(self, width: int) -> None:
        """在紧凑窗口宽度下将左侧导航折叠为顶部横向导航条并纵向堆叠宽表单行。"""
        text_scale = self._effective_text_scale()
        compact = width < T.HOST_COMPACT_BREAKPOINT
        content_compact = width < int(round(T.HOST_COMPACT_BREAKPOINT * text_scale))
        body_dir = QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        nav_dir = QBoxLayout.Direction.LeftToRight if compact else QBoxLayout.Direction.TopToBottom
        topbar_dir = (
            QBoxLayout.Direction.TopToBottom
            if content_compact
            else QBoxLayout.Direction.LeftToRight
        )

        if self._body_lay.direction() != body_dir:
            self._body_lay.setDirection(body_dir)
        if self._nav_lay.direction() != nav_dir:
            self._nav_lay.setDirection(nav_dir)
        if self._topbar_lay.direction() != topbar_dir:
            self._topbar_lay.setDirection(topbar_dir)
            self._tb_badges_lay.setAlignment(
                Qt.AlignmentFlag.AlignLeft if content_compact else Qt.AlignmentFlag.AlignRight
            )

        self._nav_cap.setVisible(not compact)
        if compact:
            self._nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self._nav_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._nav_lay.setContentsMargins(10, 6, 10, 6)
            self._nav_scroll.setMinimumWidth(0)
            self._nav_scroll.setMaximumWidth(16777215)
            self._nav.setMinimumWidth(0)
            self._nav_lay.activate()
            nav_hint = self._nav.sizeHint()
            self._nav.setMinimumWidth(nav_hint.width())
            self._nav.adjustSize()
            hbar_h = (
                self._nav_scroll.horizontalScrollBar().sizeHint().height()
                if nav_hint.width() > width
                else 0
            )
            nav_h = max(44, nav_hint.height() + hbar_h + 8)
            self._nav_scroll.setMinimumHeight(nav_h)
            self._nav_scroll.setMaximumHeight(nav_h + 4)
        else:
            self._nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._nav_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self._nav_lay.setContentsMargins(10, 14, 10, 12)
            self._nav.setMinimumWidth(0)
            nav_w = max(T.HOST_SIDEBAR_W, min(int(round(T.HOST_SIDEBAR_W * text_scale)), 280))
            self._nav_scroll.setMinimumWidth(nav_w)
            self._nav_scroll.setMaximumWidth(nav_w)
            self._nav_scroll.setMinimumHeight(0)
            self._nav_scroll.setMaximumHeight(16777215)

        row_dir = (
            QBoxLayout.Direction.TopToBottom
            if content_compact
            else QBoxLayout.Direction.LeftToRight
        )
        for row in self._responsive_rows:
            if row.direction() != row_dir:
                row.setDirection(row_dir)
        self._compact_mode = compact

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_responsive_layout(self.width())

    def _make_nav_handler(self, idx: int) -> Any:
        def _handler() -> None:
            self._select_page(idx)

        return _handler

    def _on_open_update(self) -> None:
        if self._update_url:
            open_url(self._update_url)

    # ------------------------- 页面构建 -------------------------

    @staticmethod
    def _wrap_scroll(inner: QWidget) -> QScrollArea:
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setWidget(inner)
        return sc

    def _build_overview_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        room_card = SectionCard(
            "房间、连接模式与邀请地址",
            "选择本机测试、局域网或 SakuraFrp 穿透模式，在线热切监听并生成可用 CP3 邀请码",
            parent=page,
        )
        row1 = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        row1.setSpacing(10)
        self._responsive_rows.append(row1)
        self._room_name_in = QLineEdit(room_card)
        self._room_name_in.setPlaceholderText("如：周末开黑小队")
        self._public_addr_in = QLineEdit(room_card)
        self._public_addr_in.setPlaceholderText("如 192.168.1.20:5700 或 frp.example.com:20001")
        self._public_addr_in.textChanged.connect(self._on_public_addr_changed)
        room_field = LabeledField(
            "房间名",
            self._room_name_in,
            description="房间显示名称，如：周末开黑小队",
            parent=room_card,
        )
        addr_field = LabeledField(
            "公网或局域网地址",
            self._public_addr_in,
            description="供好友连接的公网或局域网地址，如 192.168.1.20:5700 或 frp.example.com:20001",
            parent=room_card,
        )
        save_room_btn = QPushButton("保存并同步", room_card)
        save_room_btn.clicked.connect(self._on_save_room_info)
        self._probe_btn = QPushButton("连通性自检", room_card)
        self._probe_btn.clicked.connect(self._on_probe_tunnel)
        row1_btns = QHBoxLayout()
        row1_btns.setContentsMargins(0, 0, 0, 0)
        row1_btns.setSpacing(8)
        row1_btns.addWidget(save_room_btn, 0, Qt.AlignmentFlag.AlignBottom)
        row1_btns.addWidget(self._probe_btn, 0, Qt.AlignmentFlag.AlignBottom)
        row1.addWidget(room_field, 1)
        row1.addWidget(addr_field, 2)
        row1.addLayout(row1_btns)
        room_card.body.addLayout(row1)

        listen_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        listen_row.setSpacing(10)
        self._responsive_rows.append(listen_row)
        self._conn_mode_combo = QComboBox(room_card)
        self._conn_mode_combo.addItem("本机测试（仅本机 127.0.0.1）", "local")
        self._conn_mode_combo.addItem("局域网（监听 0.0.0.0）", "lan")
        self._conn_mode_combo.addItem("SakuraFrp 穿透（监听 127.0.0.1）", "frp")
        self._conn_mode_combo.setToolTip(
            "本机测试仅允许本机回环预览；局域网监听 0.0.0.0 供同网段队友直连；SakuraFrp 保持 127.0.0.1 由隧道转发"
        )
        self._conn_mode_combo.currentIndexChanged.connect(self._on_conn_mode_changed)
        listen_row.addWidget(
            bind_accessible_label(
                "连接模式",
                self._conn_mode_combo,
                description="选择共享端监听与连接模式：本机测试、局域网或 SakuraFrp 穿透",
                parent=room_card,
            )
        )
        listen_row.addWidget(self._conn_mode_combo)
        listen_row.addSpacing(10)
        self._port_spin = QSpinBox(room_card)
        self._port_spin.setRange(1, 65535)
        self._port_spin.setValue(5700)
        self._port_spin.valueChanged.connect(self._on_port_spin_changed)
        listen_row.addWidget(
            bind_accessible_label(
                "监听端口",
                self._port_spin,
                description="共享端 TCP 监听端口，范围 1~65535",
                parent=room_card,
            )
        )
        listen_row.addWidget(self._port_spin)
        self._apply_listen_btn = QPushButton("应用监听设置", room_card)
        self._apply_listen_btn.clicked.connect(self._on_apply_listen)
        listen_row.addWidget(self._apply_listen_btn)
        listen_row.addStretch(1)
        room_card.body.addLayout(listen_row)

        fp_row = QHBoxLayout()
        fp_row.setSpacing(8)
        self._overview_fp_in = QLineEdit(room_card)
        self._overview_fp_in.setProperty("role", "mono-readonly")
        self._overview_fp_in.setReadOnly(True)
        self._overview_fp_in.setPlaceholderText("等待加载主机 TLS 证书 SHA-256 指纹…")
        self._overview_fp_in.setToolTip("手工直连观看端核对主机证书时使用此 SHA-256 指纹")
        self._overview_copy_fp_btn = QPushButton("复制指纹", room_card)
        self._overview_copy_fp_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._overview_copy_fp_btn.setEnabled(False)
        self._overview_copy_fp_btn.setAccessibleName("复制主机 TLS 证书 SHA-256 指纹")
        self._overview_copy_fp_btn.clicked.connect(self._on_copy_cert_fingerprint)
        fp_row.addWidget(
            bind_accessible_label(
                "证书指纹",
                self._overview_fp_in,
                description="当前主机 TLS 证书的 SHA-256 指纹（只读可选中）",
                parent=room_card,
            )
        )
        fp_row.addWidget(self._overview_fp_in, 1)
        fp_row.addWidget(self._overview_copy_fp_btn)
        room_card.body.addLayout(fp_row)

        self._lan_helper_frame = QWidget(room_card)
        self._lan_helper_frame.setProperty("role", "transparent")
        lan_helper_lay = QVBoxLayout(self._lan_helper_frame)
        lan_helper_lay.setContentsMargins(0, 0, 0, 0)
        lan_helper_lay.setSpacing(6)
        lan_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        lan_row.setSpacing(10)
        self._responsive_rows.append(lan_row)
        self._lan_ip_lbl = plain_label("", self._lan_helper_frame, role="mono")
        self._lan_ip_combo = QComboBox(self._lan_helper_frame)
        self._lan_ip_combo.setMinimumWidth(180)
        self._lan_ip_combo.setToolTip("检测到的本机局域网 IPv4 地址（已附加当前监听端口）")
        self._lan_ip_combo_lbl = bind_accessible_label(
            "局域网候选地址",
            self._lan_ip_combo,
            description="选择检测到的本机私网 IPv4 地址并一键填入邀请地址",
            parent=self._lan_helper_frame,
        )
        self._fill_lan_btn = QPushButton("填入局域网地址", self._lan_helper_frame)
        self._fill_lan_btn.clicked.connect(self._on_fill_lan_addr)
        lan_row.addWidget(self._lan_ip_lbl)
        lan_row.addWidget(self._lan_ip_combo_lbl)
        lan_row.addWidget(self._lan_ip_combo)
        lan_row.addWidget(self._fill_lan_btn)
        lan_row.addStretch(1)
        lan_helper_lay.addLayout(lan_row)

        self._lan_fw_hint = plain_label(
            "提示：局域网队友连接时，请确认 Windows 防火墙允许 CoopPeek 通过当前端口。",
            self._lan_helper_frame,
            role="hint",
            word_wrap=True,
        )
        lan_helper_lay.addWidget(self._lan_fw_hint)
        room_card.body.addWidget(self._lan_helper_frame)
        self._refresh_detected_lan_ip()

        self._frp_helper_frame = QFrame(room_card)
        self._frp_helper_frame.setProperty("role", "warning-banner")
        self._frp_helper_frame.setVisible(False)
        frp_h_lay = QHBoxLayout(self._frp_helper_frame)
        frp_h_lay.setContentsMargins(12, 8, 12, 8)
        frp_h_lay.setSpacing(10)
        self._frp_helper_lbl = plain_label("", self._frp_helper_frame, word_wrap=True)
        self._frp_helper_open_btn = QPushButton("前往内网穿透 (SakuraFrp)", self._frp_helper_frame)
        self._frp_helper_open_btn.setProperty("variant", "primary")
        self._frp_helper_open_btn.clicked.connect(self._make_nav_handler(3))
        frp_h_lay.addWidget(self._frp_helper_lbl, 1)
        frp_h_lay.addWidget(self._frp_helper_open_btn)
        room_card.body.addWidget(self._frp_helper_frame)

        self._invite_warn_frame = QFrame(room_card)
        self._invite_warn_frame.setProperty("role", "auth-banner")
        self._invite_warn_frame.setVisible(False)
        warn_lay = QVBoxLayout(self._invite_warn_frame)
        warn_lay.setContentsMargins(12, 10, 12, 10)
        warn_lay.setSpacing(8)
        self._invite_warn_lbl = plain_label("", self._invite_warn_frame, word_wrap=True)
        warn_lay.addWidget(self._invite_warn_lbl)
        warn_btns = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        warn_btns.setSpacing(8)
        self._responsive_rows.append(warn_btns)
        self._warn_enable_lan_btn = QPushButton(
            "切换为局域网模式并填入本机 IP", self._invite_warn_frame
        )
        self._warn_enable_lan_btn.setProperty("variant", "primary")
        self._warn_enable_lan_btn.clicked.connect(self._on_quick_enable_lan)
        self._warn_open_frp_btn = QPushButton("前往内网穿透 (SakuraFrp)", self._invite_warn_frame)
        self._warn_open_frp_btn.clicked.connect(self._make_nav_handler(3))
        self._warn_copy_local_btn = QPushButton(
            "复制仅本机测试邀请码 (127.0.0.1)", self._invite_warn_frame
        )
        self._warn_copy_local_btn.setVisible(False)
        self._warn_copy_local_btn.clicked.connect(self._on_copy_local_test_invite)
        warn_btns.addWidget(self._warn_enable_lan_btn)
        warn_btns.addWidget(self._warn_open_frp_btn)
        warn_btns.addWidget(self._warn_copy_local_btn)
        warn_btns.addStretch(1)
        warn_lay.addLayout(warn_btns)
        room_card.body.addWidget(self._invite_warn_frame)
        lay.addWidget(room_card)

        cli_card = SectionCard("在线观看者", "实时查看每个队友的码率与健康度", parent=page)
        self._clients_count_pill = PillBadge("0 人在线", tone="neutral", parent=cli_card)
        cli_card.header_row.addWidget(self._clients_count_pill)
        self._kick_all_btn = QPushButton("全部踢出", cli_card)
        self._kick_all_btn.setProperty("variant", "danger")
        self._kick_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._kick_all_btn.setAccessibleName("踢出全部在线观看者")
        self._kick_all_btn.setToolTip("断开当前所有在线观看者的连接")
        self._kick_all_btn.setEnabled(False)
        self._kick_all_btn.clicked.connect(self._on_kick_all)
        cli_card.header_row.addWidget(self._kick_all_btn)
        self._clients_box = QVBoxLayout()
        self._clients_box.setSpacing(4)
        self._empty_clients_lbl = plain_label(
            "暂无队友连接，点击右上角「复制 CP3 邀请码」发给好友即可加入。",
            cli_card,
            role="muted",
        )
        self._clients_box.addWidget(self._empty_clients_lbl)
        cli_card.body.addLayout(self._clients_box)
        lay.addWidget(cli_card)

        update_card = SectionCard(
            "应用更新",
            "默认关闭联网检查以保护隐私；开启后启动时检查 GitHub Releases，也可随时手动检查",
            parent=page,
        )
        upd_row = QHBoxLayout()
        upd_row.setSpacing(12)
        self._update_en_chk = ToggleSwitch("启动时自动检查更新（GitHub Releases）", update_card)
        self._update_en_chk.toggled.connect(self._on_update_check_toggled)
        self._check_update_btn = QPushButton("立即检查更新", update_card)
        self._check_update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._check_update_btn.clicked.connect(self._on_manual_update_check)
        upd_row.addWidget(self._update_en_chk, 1)
        upd_row.addWidget(self._check_update_btn)
        update_card.body.addLayout(upd_row)
        lay.addWidget(update_card)

        lay.addStretch(1)
        return self._wrap_scroll(page)

    def _build_video_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        card = SectionCard(
            "画面流畅度与清晰度",
            "分辨率、帧率、自动画质调节及高级编码选项保存后均实时生效",
            parent=page,
        )

        r0 = QHBoxLayout()
        self._res_combo = QComboBox(card)
        for label, width in SHARE_RESOLUTION_PRESETS:
            self._res_combo.addItem(label, width)
        default_res_idx = self._res_combo.findData(1280)
        if default_res_idx >= 0:
            self._res_combo.setCurrentIndex(default_res_idx)
        r0.addWidget(
            bind_accessible_label(
                "输出分辨率",
                self._res_combo,
                description="传输画面最大宽度预设，保存后实时生效",
                parent=card,
            )
        )
        r0.addWidget(self._res_combo)
        r0.addStretch(1)
        card.body.addLayout(r0)

        r1 = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        r1.setSpacing(8)
        self._responsive_rows.append(r1)
        self._fps_spin = QSpinBox(card)
        self._fps_spin.setRange(5, 120)
        self._fps_spin.setValue(30)
        r1.addWidget(
            bind_accessible_label(
                "目标帧率 (FPS)",
                self._fps_spin,
                description="每秒画面刷新次数，推荐 30 或 60，范围 5~120",
                parent=card,
            )
        )
        r1.addWidget(self._fps_spin)
        r1.addStretch(1)
        card.body.addLayout(r1)

        self._abr_chk = ToggleSwitch(
            "网络波动时自动调节画质（卡顿时自动降码率，恢复后自动提清）",
            card,
        )
        self._abr_chk.setChecked(True)
        card.body.addWidget(self._abr_chk)

        self._video_adv_section = CollapsibleSection(
            "高级画质与编码选项",
            expanded=False,
            description="展开或收起画面缩放比例、目标码率与编码方案偏好等高级设置",
            parent=card,
        )

        adv_r1 = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        adv_r1.setSpacing(8)
        self._responsive_rows.append(adv_r1)
        self._scale_spin = QDoubleSpinBox(self._video_adv_section.content)
        self._scale_spin.setRange(0.25, 1.0)
        self._scale_spin.setSingleStep(0.05)
        self._scale_spin.setValue(0.75)
        adv_r1.addWidget(
            bind_accessible_label(
                "画面缩放比例",
                self._scale_spin,
                description="输出分辨率缩放比例，范围 0.25~1.00",
                parent=self._video_adv_section.content,
            )
        )
        adv_r1.addWidget(self._scale_spin)
        adv_r1.addSpacing(16)
        self._br_spin = QSpinBox(self._video_adv_section.content)
        self._br_spin.setRange(300, 12000)
        self._br_spin.setSingleStep(200)
        self._br_spin.setValue(2000)
        adv_r1.addWidget(
            bind_accessible_label(
                "目标码率 (kbps)",
                self._br_spin,
                description="画面传输目标码率，单位 kbps，范围 300~12000",
                parent=self._video_adv_section.content,
            )
        )
        adv_r1.addWidget(self._br_spin)
        adv_r1.addStretch(1)
        self._video_adv_section.body.addLayout(adv_r1)

        adv_r2 = QHBoxLayout()
        self._enc_combo = QComboBox(self._video_adv_section.content)
        for key, label in _ENCODER_OPTIONS:
            self._enc_combo.addItem(label, key)
        adv_r2.addWidget(
            bind_accessible_label(
                "编码方案偏好",
                self._enc_combo,
                description="优先使用的画面编码方案，保存后实时切换",
                parent=self._video_adv_section.content,
            )
        )
        adv_r2.addWidget(self._enc_combo)
        adv_r2.addStretch(1)
        self._video_adv_section.body.addLayout(adv_r2)
        card.body.addWidget(self._video_adv_section)

        save_btn = QPushButton("保存画质设置", card)
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._on_save_video)
        card.body.addWidget(save_btn, alignment=Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(card)
        lay.addStretch(1)
        return self._wrap_scroll(page)

    def _build_capture_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        card = SectionCard(
            "共享画面来源",
            "选择要共享给队友的显示器或游戏窗口，切换后立即生效（移动或缩放窗口会自动追踪）",
            parent=page,
        )

        r0 = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        r0.setSpacing(10)
        self._responsive_rows.append(r0)
        self._capture_mode_combo = QComboBox(card)
        self._capture_mode_combo.addItem("整屏 / 显示器", "monitor")
        self._capture_mode_combo.addItem("指定应用窗口（自动追踪）", "window")
        self._capture_mode_combo.addItem("自定义局部区域", "region")
        self._capture_mode_combo.currentIndexChanged.connect(self._on_capture_mode_changed)
        r0.addWidget(
            bind_accessible_label(
                "采集模式",
                self._capture_mode_combo,
                description="选择共享整台显示器、自动追踪应用窗口或仅共享自定义区域",
                parent=card,
            )
        )
        r0.addWidget(self._capture_mode_combo, 1)
        self._refresh_sources_btn = QPushButton("刷新源列表", card)
        self._refresh_sources_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_sources_btn.setToolTip("重新扫描当前连接的显示器与可见应用窗口")
        self._refresh_sources_btn.clicked.connect(self._on_refresh_capture_sources)
        r0.addWidget(self._refresh_sources_btn)
        card.body.addLayout(r0)

        r1 = QHBoxLayout()
        r1.setSpacing(10)
        self._mon_combo = QComboBox(card)
        for label in self._monitors:
            self._mon_combo.addItem(label)
        r1.addWidget(
            bind_accessible_label(
                "目标显示器",
                self._mon_combo,
                description="选择要共享的显示器编号",
                parent=card,
            )
        )
        r1.addWidget(self._mon_combo, 1)
        card.body.addLayout(r1)

        rw = QHBoxLayout()
        rw.setSpacing(10)
        self._win_combo = QComboBox(card)
        self._populate_window_combo()
        rw.addWidget(
            bind_accessible_label(
                "目标窗口",
                self._win_combo,
                description="选择要追踪共享的可见应用窗口",
                parent=card,
            )
        )
        rw.addWidget(self._win_combo, 1)
        card.body.addLayout(rw)

        self._capture_warn_frame = QFrame(card)
        self._capture_warn_frame.setProperty("role", "warning-banner")
        self._capture_warn_frame.setVisible(False)
        cw_lay = QHBoxLayout(self._capture_warn_frame)
        cw_lay.setContentsMargins(12, 8, 12, 8)
        cw_lay.setSpacing(8)
        self._capture_warn_lbl = plain_label("", self._capture_warn_frame, word_wrap=True)
        cw_lay.addWidget(self._capture_warn_lbl, 1)
        card.body.addWidget(self._capture_warn_frame)

        self._capture_adv_section = CollapsibleSection(
            "高级采集与裁剪选项",
            expanded=False,
            description="展开或收起画面捕获方式与自定义裁剪坐标设置",
            parent=card,
        )

        adv_b = QHBoxLayout()
        self._backend_combo = QComboBox(self._capture_adv_section.content)
        for key, label in _CAPTURE_BACKEND_OPTIONS:
            self._backend_combo.addItem(label, key)
        adv_b.addWidget(
            bind_accessible_label(
                "画面捕获方式",
                self._backend_combo,
                description="默认使用硬件加速捕获，如游戏画面黑屏可切换为通用兼容捕获",
                parent=self._capture_adv_section.content,
            )
        )
        adv_b.addWidget(self._backend_combo)
        adv_b.addStretch(1)
        self._capture_adv_section.body.addLayout(adv_b)

        r2 = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        r2.setSpacing(8)
        self._responsive_rows.append(r2)
        self._reg_x = QSpinBox(self._capture_adv_section.content)
        self._reg_y = QSpinBox(self._capture_adv_section.content)
        self._reg_w = QSpinBox(self._capture_adv_section.content)
        self._reg_h = QSpinBox(self._capture_adv_section.content)
        for sp in (self._reg_x, self._reg_y, self._reg_w, self._reg_h):
            sp.setRange(0, 8192)
        region_hint = "宽高为 0 表示共享整个显示器；填入具体像素后仅推送局部区域"
        r2.addWidget(
            bind_accessible_label(
                "左:",
                self._reg_x,
                accessible_name="裁剪区域左偏移 (像素)",
                description=region_hint,
                parent=self._capture_adv_section.content,
            )
        )
        r2.addWidget(self._reg_x)
        r2.addWidget(
            bind_accessible_label(
                "上:",
                self._reg_y,
                accessible_name="裁剪区域上偏移 (像素)",
                description=region_hint,
                parent=self._capture_adv_section.content,
            )
        )
        r2.addWidget(self._reg_y)
        r2.addWidget(
            bind_accessible_label(
                "宽:",
                self._reg_w,
                accessible_name="裁剪区域宽度 (像素)",
                description=region_hint,
                parent=self._capture_adv_section.content,
            )
        )
        r2.addWidget(self._reg_w)
        r2.addWidget(
            bind_accessible_label(
                "高:",
                self._reg_h,
                accessible_name="裁剪区域高度 (像素)",
                description=region_hint,
                parent=self._capture_adv_section.content,
            )
        )
        r2.addWidget(self._reg_h)
        self._capture_adv_section.body.addLayout(r2)

        hint = plain_label(
            "应用窗口模式会自动追踪窗口移动与缩放；自定义局部区域模式下宽高为 0 表示共享整个显示器。",
            self._capture_adv_section.content,
            role="hint",
            word_wrap=True,
        )
        self._capture_adv_section.body.addWidget(hint)
        card.body.addWidget(self._capture_adv_section)

        self._audio_en_chk = ToggleSwitch("共享系统音频（WASAPI 环回 · Opus 48kHz 立体声）", card)
        self._audio_en_chk.setChecked(False)
        self._audio_en_chk.toggled.connect(self._on_audio_enabled_toggled)
        card.body.addWidget(self._audio_en_chk)

        btn_row = QHBoxLayout()
        apply_btn = QPushButton("立即热切换采集源", card)
        apply_btn.setProperty("variant", "primary")
        apply_btn.clicked.connect(self._on_apply_capture)
        reset_btn = QPushButton("恢复整屏采集", card)
        reset_btn.clicked.connect(self._on_reset_region)
        btn_row.addWidget(apply_btn)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        card.body.addLayout(btn_row)

        self._sync_capture_mode_controls()
        lay.addWidget(card)
        lay.addStretch(1)
        return self._wrap_scroll(page)

    def _build_frp_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        import_card = SectionCard(
            "一键粘贴导入 SakuraFrp 配置",
            "在 SakuraFrp 控制台复制隧道配置后，点击下方按钮自动填充访问密钥、隧道 ID 与公网地址",
            parent=page,
        )
        self._frp_paste_in = QPlainTextEdit(import_card)
        self._frp_paste_in.setTabChangesFocus(True)
        self._frp_paste_in.setPlaceholderText(
            "粘贴 frpc.ini 或 frpc.toml 配置文本，或直接点击「从剪贴板一键粘贴」…"
        )
        self._frp_paste_in.ensurePolished()
        paste_line_h = max(14, self._frp_paste_in.fontMetrics().lineSpacing())
        self._frp_paste_in.setMinimumHeight(max(88, paste_line_h * 4 + 16))
        self._frp_paste_in.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        import_card.body.addWidget(
            bind_accessible_label(
                "frpc 配置片段",
                self._frp_paste_in,
                description="粘贴 frpc.ini 或 frpc.toml 文本以一键填充 FRP 参数",
                parent=import_card,
            )
        )
        import_card.body.addWidget(self._frp_paste_in)
        irow = QHBoxLayout()
        irow.setSpacing(8)
        self._frp_import_btn = QPushButton("解析并填充配置", import_card)
        self._frp_import_btn.setProperty("variant", "primary")
        self._frp_import_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._frp_import_btn.clicked.connect(self._on_import_frpc_config)
        self._frp_paste_clip_btn = QPushButton("从剪贴板一键粘贴", import_card)
        self._frp_paste_clip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._frp_paste_clip_btn.setAccessibleName("从剪贴板一键粘贴 SakuraFrp 配置")
        self._frp_paste_clip_btn.setAccessibleDescription(
            "读取剪贴板中的 SakuraFrp 配置并同步填充访问密钥、隧道 ID 与公网地址"
        )
        self._frp_paste_clip_btn.setToolTip(
            "直接读取剪贴板中的 SakuraFrp 配置文件并自动填充全部隧道字段与概览页公网地址"
        )
        self._frp_paste_clip_btn.clicked.connect(self._on_paste_frpc_clipboard)
        self._frp_panel_btn = QPushButton("打开 SakuraFrp 控制台", import_card)
        self._frp_panel_btn.setProperty("variant", "ghost")
        self._frp_panel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._frp_panel_btn.setAccessibleName("打开 SakuraFrp 网页控制台")
        self._frp_panel_btn.setAccessibleDescription(
            "在默认浏览器中打开 SakuraFrp 控制台以复制隧道配置"
        )
        self._frp_panel_btn.setToolTip(plain_tooltip("在浏览器中打开 %s" % PANEL_URL))
        self._frp_panel_btn.clicked.connect(self._on_open_frp_panel)
        irow.addWidget(self._frp_import_btn)
        irow.addWidget(self._frp_paste_clip_btn)
        irow.addWidget(self._frp_panel_btn)
        irow.addStretch(1)
        import_card.body.addLayout(irow)

        self._frp_port_warn_frame = QFrame(import_card)
        self._frp_port_warn_frame.setProperty("role", "auth-banner")
        self._frp_port_warn_frame.setVisible(False)
        pw_lay = QHBoxLayout(self._frp_port_warn_frame)
        pw_lay.setContentsMargins(12, 8, 12, 8)
        pw_lay.setSpacing(10)
        self._frp_port_warn_lbl = plain_label("", self._frp_port_warn_frame, word_wrap=True)
        self._frp_align_port_btn = QPushButton("一键对齐监听端口", self._frp_port_warn_frame)
        self._frp_align_port_btn.setProperty("variant", "primary")
        self._frp_align_port_btn.clicked.connect(self._on_align_frp_port)
        pw_lay.addWidget(self._frp_port_warn_lbl, 1)
        pw_lay.addWidget(self._frp_align_port_btn)
        import_card.body.addWidget(self._frp_port_warn_frame)
        lay.addWidget(import_card)

        card = SectionCard(
            "SakuraFrp 内网穿透",
            "在一处完成访问密钥、隧道 ID、公网地址与 frpc.exe 路径配置并一键启停隧道",
            parent=page,
        )

        self._frp_token_in = QLineEdit(card)
        self._frp_token_in.setEchoMode(QLineEdit.EchoMode.Password)
        self._frp_token_in.setPlaceholderText("SakuraFrp 访问密钥（token）")
        self._frp_tunnels_in = QLineEdit(card)
        self._frp_tunnels_in.setPlaceholderText("隧道 ID（多个用逗号分隔，如 123456）")
        self._frp_public_addr_in = QLineEdit(card)
        self._frp_public_addr_in.setPlaceholderText(
            "公网访问地址（如 frp.example.com:20001，与概览页实时同步）"
        )
        self._frp_public_addr_in.textChanged.connect(self._on_frp_public_addr_changed)
        self._frp_path_in = QLineEdit(card)
        self._frp_path_in.setPlaceholderText("frpc.exe 路径（留空自动查找同目录或樱花启动器）")
        self._frp_browse_btn = QPushButton("浏览…", card)
        self._frp_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._frp_browse_btn.setAccessibleName("浏览选择 frpc.exe 程序")
        self._frp_browse_btn.setAccessibleDescription("打开文件选择器以指定本地 frpc.exe 路径")
        self._frp_browse_btn.setToolTip("选择本地 frpc.exe 可执行文件")
        self._frp_browse_btn.clicked.connect(self._on_browse_frpc)
        self._frp_auto_chk = ToggleSwitch("启动共享端时自动拉起 frpc", card)

        card.body.addWidget(
            bind_accessible_label(
                "访问密钥（Token）",
                self._frp_token_in,
                description="SakuraFrp 访问密钥（token）",
                parent=card,
            )
        )
        card.body.addWidget(self._frp_token_in)
        card.body.addWidget(
            bind_accessible_label(
                "隧道 ID",
                self._frp_tunnels_in,
                description="隧道 ID，多个用逗号分隔，如 123456",
                parent=card,
            )
        )
        card.body.addWidget(self._frp_tunnels_in)
        card.body.addWidget(
            bind_accessible_label(
                "公网地址（自动同步到概览页）",
                self._frp_public_addr_in,
                description="供好友连接的公网地址，与概览页公网或局域网地址字段双向同步",
                parent=card,
            )
        )
        card.body.addWidget(self._frp_public_addr_in)
        card.body.addWidget(
            bind_accessible_label(
                "frpc 程序路径",
                self._frp_path_in,
                description="frpc.exe 路径，留空自动查找同目录或樱花启动器",
                parent=card,
            )
        )
        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        path_row.addWidget(self._frp_path_in, 1)
        path_row.addWidget(self._frp_browse_btn)
        card.body.addLayout(path_row)
        card.body.addWidget(self._frp_auto_chk)

        brow = QHBoxLayout()
        save_frp = QPushButton("保存隧道配置", card)
        save_frp.clicked.connect(self._on_save_frp)
        self._frp_toggle_btn = QPushButton("启动隧道", card)
        self._frp_toggle_btn.setProperty("variant", "primary")
        self._frp_toggle_btn.clicked.connect(self._on_toggle_frp)
        brow.addWidget(save_frp)
        brow.addWidget(self._frp_toggle_btn)
        brow.addStretch(1)
        card.body.addLayout(brow)

        lay.addWidget(card)
        lay.addStretch(1)
        return self._wrap_scroll(page)

    def _build_auth_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        card = SectionCard(
            "房间访问保护",
            "开启后只有获得授权的队友才能进入房间，口令全程加密校验不明文传输",
            parent=page,
        )
        self._auth_en_chk = ToggleSwitch("开启房间访问验证（公网共享时强烈建议开启）", card)
        card.body.addWidget(self._auth_en_chk)

        self._auth_adv_section = CollapsibleSection(
            "高级准入选项",
            expanded=False,
            description="展开或收起新队友自助注册策略等高级准入设置",
            parent=card,
        )
        prow = QHBoxLayout()
        self._reg_policy_combo = QComboBox(self._auth_adv_section.content)
        for key, label in _REG_POLICY_OPTIONS:
            self._reg_policy_combo.addItem(label, key)
        prow.addWidget(
            bind_accessible_label(
                "新队友加入方式",
                self._reg_policy_combo,
                description="控制未授权队友连接时是否允许自助注册账号",
                parent=self._auth_adv_section.content,
            )
        )
        prow.addWidget(self._reg_policy_combo, 1)
        self._auth_adv_section.body.addLayout(prow)
        card.body.addWidget(self._auth_adv_section)

        brow = QHBoxLayout()
        save_auth = QPushButton("保存准入策略", card)
        save_auth.setProperty("variant", "primary")
        save_auth.clicked.connect(self._on_save_auth)
        manage_btn = QPushButton("管理授权账号…", card)
        manage_btn.clicked.connect(self._on_manage_accounts)
        brow.addWidget(save_auth)
        brow.addWidget(manage_btn)
        brow.addStretch(1)
        card.body.addLayout(brow)

        lay.addWidget(card)

        tls_card = SectionCard(
            "主机 TLS 证书指纹",
            "观看端手工输入地址直连时，请将此 SHA-256 指纹与确认弹窗逐段核对后再信任固定",
            parent=page,
        )
        auth_fp_row = QHBoxLayout()
        auth_fp_row.setSpacing(8)
        self._auth_fp_in = QLineEdit(tls_card)
        self._auth_fp_in.setProperty("role", "mono-readonly")
        self._auth_fp_in.setReadOnly(True)
        self._auth_fp_in.setPlaceholderText("等待加载主机 TLS 证书 SHA-256 指纹…")
        self._auth_fp_in.setToolTip("当前主机本地自签名 TLS 1.3 证书的 SHA-256 指纹（只读可选中）")
        self._auth_copy_fp_btn = QPushButton("复制指纹", tls_card)
        self._auth_copy_fp_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._auth_copy_fp_btn.setEnabled(False)
        self._auth_copy_fp_btn.setAccessibleName("复制主机 TLS 证书 SHA-256 指纹")
        self._auth_copy_fp_btn.clicked.connect(self._on_copy_cert_fingerprint)
        tls_card.body.addWidget(
            bind_accessible_label(
                "SHA-256 证书指纹",
                self._auth_fp_in,
                description="当前主机 TLS 证书的完整 SHA-256 十六进制指纹",
                parent=tls_card,
            )
        )
        auth_fp_row.addWidget(self._auth_fp_in, 1)
        auth_fp_row.addWidget(self._auth_copy_fp_btn)
        tls_card.body.addLayout(auth_fp_row)
        lay.addWidget(tls_card)
        lay.addStretch(1)
        return self._wrap_scroll(page)

    # ------------------------- 辅助与状态刷新 -------------------------

    @staticmethod
    def _probe_monitors() -> list[str]:
        try:
            rects = list_monitor_rects()
        except Exception:
            rects = []
        if not rects:
            return ["0: 全部屏幕", "1: 主显示器"]
        out: list[str] = []
        for idx, rect in enumerate(rects):
            left = int(rect.get("left", 0))
            top = int(rect.get("top", 0))
            w = int(rect.get("width", 0))
            h = int(rect.get("height", 0))
            name = "全部屏幕" if idx == 0 else ("显示器 %d" % idx)
            out.append("%d: %s (%dx%d @%d,%d)" % (idx, name, w, h, left, top))
        return out

    @staticmethod
    def _probe_windows() -> list[WindowInfo]:
        try:
            return list_capturable_windows()
        except Exception:
            return []

    def _populate_window_combo(self, selected_hwnd: int = 0) -> None:
        self._win_combo.clear()
        if not self._windows:
            self._win_combo.addItem("（未检测到可用应用窗口，请点击刷新源列表）", 0)
            return
        selected_idx = 0
        for idx, win in enumerate(self._windows):
            proc = (" · %s" % win.process_name) if win.process_name else ""
            label = "%s%s (%dx%d)" % (
                win.title,
                proc,
                int(win.rect["width"]),
                int(win.rect["height"]),
            )
            self._win_combo.addItem(label, win.hwnd)
            if selected_hwnd and win.hwnd == selected_hwnd:
                selected_idx = idx
        self._win_combo.setCurrentIndex(selected_idx)

    def _current_capture_mode(self) -> str:
        data = self._capture_mode_combo.currentData()
        if isinstance(data, str) and data in ("monitor", "window", "region"):
            return data
        return "monitor"

    def _sync_capture_mode_controls(self) -> None:
        mode = self._current_capture_mode()
        self._win_combo.setEnabled(mode == "window")
        self._mon_combo.setEnabled(mode != "window")
        for sp in (self._reg_x, self._reg_y, self._reg_w, self._reg_h):
            sp.setEnabled(mode == "region")

    def _on_capture_mode_changed(self, _index: int) -> None:
        self._sync_capture_mode_controls()
        if not self._loading_forms and self._current_capture_mode() == "region":
            self._capture_adv_section.set_expanded(True)

    def _on_refresh_capture_sources(self) -> None:
        """按需重新探测显示器与可见应用窗口，支持房间运行中动态发现新开游戏或插拔屏。"""
        prev_mon = self._mon_combo.currentIndex()
        prev_hwnd_data = self._win_combo.currentData()
        prev_hwnd = int(prev_hwnd_data) if isinstance(prev_hwnd_data, int) else 0

        self._monitors = self._probe_monitors()
        self._windows = self._probe_windows()

        self._mon_combo.clear()
        for label in self._monitors:
            self._mon_combo.addItem(label)
        if 0 <= prev_mon < self._mon_combo.count():
            self._mon_combo.setCurrentIndex(prev_mon)

        self._populate_window_combo(selected_hwnd=prev_hwnd)
        self._sync_capture_mode_controls()
        mon_count = (
            max(1, len(self._monitors) - 1) if len(self._monitors) > 1 else len(self._monitors)
        )
        self.set_status(
            "已刷新采集源：%d 个显示器，%d 个应用窗口" % (mon_count, len(self._windows))
        )

    def _select_page(self, index: int) -> None:
        self._stack.setCurrentIndex(index)
        for i, btn in enumerate(self._nav_buttons):
            if i == index and not btn.isChecked():
                btn.setChecked(True)

    def _load_config_into_forms(self) -> None:
        if self.runtime is None:
            return
        self._loading_forms = True
        try:
            host = cfg_section(self.runtime.cfg, "host")
            frp = cfg_section(host, "frp")
            cap = cfg_section(host, "capture")
            audio_cfg = cfg_section(host, "audio")
            codec = cfg_section(host, "codec")
            perf = cfg_section(host, "perf")
            auth = cfg_section(host, "auth")

            self._room_name_in.setText(str(host.get("room_name", "") or ""))
            public_addr = str(frp.get("public_addr", "") or "")
            self._public_addr_in.setText(public_addr)
            self._frp_public_addr_in.setText(public_addr)
            _listen_host, listen_port, _bind_all = listen_target(self.runtime.cfg)
            mode = normalize_connection_mode(self.runtime.cfg)
            midx = self._conn_mode_combo.findData(mode)
            if midx >= 0:
                self._conn_mode_combo.setCurrentIndex(midx)
            self._port_spin.setValue(listen_port)

            self._fps_spin.setValue(safe_int(host.get("fps", 30), 30, 5, 120, warn=False))
            self._scale_spin.setValue(
                safe_float(host.get("scale", 0.75), 0.75, 0.25, 1.0, warn=False)
            )
            raw_tw = codec.get("target_width", 1280)
            target_width = safe_int(0 if raw_tw is None else raw_tw, 1280, 0, warn=False)
            self._set_resolution_value(target_width)
            enc = normalize_encoder_sel(codec.get("encoder", "auto"))
            eidx = self._enc_combo.findData(enc)
            if eidx >= 0:
                self._enc_combo.setCurrentIndex(eidx)
            self._br_spin.setValue(
                safe_int(codec.get("bitrate_kbps", 2000), 2000, 300, 12000, warn=False)
            )
            self._abr_chk.setChecked(bool(perf.get("adaptive", True)))

            mon = safe_int(
                cap.get("monitor", 1), 1, 0, max(0, self._mon_combo.count() - 1), warn=False
            )
            if 0 <= mon < self._mon_combo.count():
                self._mon_combo.setCurrentIndex(mon)
            bidx = self._backend_combo.findData(str(cap.get("backend", "dxgi") or "dxgi"))
            if bidx >= 0:
                self._backend_combo.setCurrentIndex(bidx)
            reg = cap.get("region")
            if isinstance(reg, dict):
                self._reg_x.setValue(safe_int(reg.get("left", 0), 0, 0, 8192, warn=False))
                self._reg_y.setValue(safe_int(reg.get("top", 0), 0, 0, 8192, warn=False))
                self._reg_w.setValue(safe_int(reg.get("width", 0), 0, 0, 8192, warn=False))
                self._reg_h.setValue(safe_int(reg.get("height", 0), 0, 0, 8192, warn=False))
            saved_hwnd = safe_int(cap.get("window_hwnd", 0), 0, 0, warn=False)
            if saved_hwnd > 0:
                widx = self._win_combo.findData(saved_hwnd)
                if widx >= 0:
                    self._win_combo.setCurrentIndex(widx)
                cap_mode = "window"
            elif isinstance(reg, dict) and safe_int(reg.get("width", 0), 0, 0, warn=False) > 0:
                cap_mode = "region"
            else:
                cap_mode = "monitor"
            cm_idx = self._capture_mode_combo.findData(cap_mode)
            if cm_idx >= 0:
                self._capture_mode_combo.setCurrentIndex(cm_idx)
            self._sync_capture_mode_controls()
            self._audio_en_chk.setChecked(bool(audio_cfg.get("enabled", False)))

            self._frp_token_in.setText(decrypt_frp_token(frp))
            self._frp_tunnels_in.setText(str(frp.get("tunnel_ids", "") or ""))
            self._frp_path_in.setText(str(frp.get("frpc_path", "frpc.exe") or ""))
            self._frp_auto_chk.setChecked(bool(frp.get("auto_start", False)))

            self._auth_en_chk.setChecked(bool(auth.get("enabled", True)))
            pol = register_policy(auth)
            pidx = self._reg_policy_combo.findData(pol)
            if pidx >= 0:
                self._reg_policy_combo.setCurrentIndex(pidx)

            update_cfg = cfg_section(self.runtime.cfg, "update_check")
            self._update_en_chk.setChecked(bool(update_cfg.get("enabled", False)))
            self.set_cert_fingerprint(self._read_runtime_cert_fp())
        finally:
            self._loading_forms = False
        self._refresh_lan_ip_options()
        self._refresh_connection_guidance()

    def _set_resolution_value(self, target_width: int) -> None:
        tw = max(0, int(target_width))
        while self._res_combo.count() > len(SHARE_RESOLUTION_PRESETS):
            self._res_combo.removeItem(self._res_combo.count() - 1)
        idx = self._res_combo.findData(tw)
        if idx >= 0:
            self._res_combo.setCurrentIndex(idx)
            return
        self._res_combo.addItem("自定义 (%dpx)" % tw, tw)
        self._res_combo.setCurrentIndex(self._res_combo.count() - 1)

    def _current_target_width(self) -> int:
        data = self._res_combo.currentData()
        if isinstance(data, int):
            return max(0, data)
        return safe_int(data, 1280, 0, warn=False)

    def _current_encoder_key(self) -> str:
        data = self._enc_combo.currentData()
        return normalize_encoder_sel(data if isinstance(data, str) else "auto")

    # ------------------------- 公开更新方法（也供截图脚本直接调用） -------------------------

    def set_server_status(self, text: str, state: str = "ok") -> None:
        key = (text, state)
        if key == self._last_server_status:
            return
        self._last_server_status = key
        self._srv_lbl.setText(text)
        self._srv_dot.set_state(state)
        get_announcer().announce(
            self._srv_lbl,
            text,
            urgency="assertive" if state == "error" else "polite",
        )

    def set_perf_text(self, text: str, tone: str = "online") -> None:
        self._perf_pill.setText(text)
        self._perf_pill.set_tone(tone)

    def set_net_status(
        self,
        text: str,
        state: str = "neutral",
        *,
        tooltip: str = "",
    ) -> None:
        norm_state = {
            "ok": "ok",
            "error": "error",
            "fail": "error",
            "busy": "busy",
            "neutral": "neutral",
            "unknown": "neutral",
        }.get(state, "neutral")
        key = (text, norm_state, tooltip)
        if key == self._last_net_status:
            return
        self._last_net_status = key
        self._net_pill.setText(text)
        self._net_pill.setToolTip(plain_tooltip(tooltip))
        tone = {"ok": "online", "busy": "busy", "error": "error"}.get(norm_state, "neutral")
        self._net_pill.set_tone(tone)
        is_busy = norm_state == "busy"
        self._probe_btn.setEnabled(not is_busy)
        self._probe_btn.setText("自检中…" if is_busy else "连通性自检")
        get_announcer().announce(
            self._net_pill,
            "网络状态：%s" % (tooltip or text),
            urgency="assertive" if norm_state == "error" else "polite",
        )

    def _apply_net_status_snapshot(self, net: dict[str, Any]) -> None:
        net_state = str(net.get("state", "unknown") or "unknown")
        net_detail = str(net.get("detail", "未自检") or "未自检")
        pill_label = (
            net_detail[: _NET_PILL_MAX_CHARS - 1] + "…"
            if len(net_detail) > _NET_PILL_MAX_CHARS
            else net_detail
        )
        ui_net_state = {
            "ok": "ok",
            "fail": "error",
            "error": "error",
            "unknown": "neutral",
        }.get(net_state, "busy")
        self.set_net_status(pill_label, ui_net_state, tooltip=net_detail)

    def _reset_net_status(self) -> None:
        if self.runtime is not None:
            setter = getattr(self.runtime, "set_net_status", None)
            if callable(setter):
                setter("unknown", "未自检")
        self.set_net_status("未自检", "neutral", tooltip="未自检")

    def set_frp_status(self, running: bool) -> None:
        running_flag = bool(running)
        prev_running = self._last_frp_running
        if running_flag == prev_running:
            return
        self._last_frp_running = running_flag
        text = "隧道运行中" if running_flag else "隧道未启动"
        self._frp_pill.setText(text)
        self._frp_pill.set_tone("online" if running_flag else "neutral")
        self._frp_toggle_btn.setText("停止隧道" if running_flag else "启动隧道")
        self._frp_toggle_btn.setProperty("variant", "danger" if running_flag else "primary")
        self._frp_toggle_btn.style().unpolish(self._frp_toggle_btn)
        self._frp_toggle_btn.style().polish(self._frp_toggle_btn)
        get_announcer().announce(self._frp_pill, text, urgency="polite")
        if prev_running is True and not running_flag:
            self._reset_net_status()
        self._refresh_connection_guidance()

    def set_room_fields(self, room_name: str, public_addr: str) -> None:
        self._room_name_in.setText(room_name)
        self._public_addr_in.setText(public_addr)
        if self._frp_public_addr_in.text() != public_addr:
            self._frp_public_addr_in.setText(public_addr)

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
        if isinstance(widget, ClientMetricRow):
            return widget.kick_btn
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

    def _overview_focus_fallbacks(self) -> list[QWidget | None]:
        fallbacks: list[QWidget | None] = [
            self._kick_all_btn,
            self._apply_listen_btn,
            self._probe_btn,
            self._check_update_btn,
        ]
        if self._nav_buttons:
            fallbacks.append(self._nav_buttons[0])
        return fallbacks

    def _pick_focus_target(
        self,
        candidates: Sequence[QWidget | None],
        *,
        exclude: set[QWidget],
    ) -> QWidget | None:
        for cand in (*candidates, *self._overview_focus_fallbacks()):
            target = self._focus_target_for(cand)
            if self._is_focusable_target(target, exclude=exclude):
                return target
        return None

    def _relocate_focus_if_within(
        self,
        losing: QWidget | Sequence[QWidget],
        candidates: Sequence[QWidget | None] = (),
        *,
        extra_exclude: Sequence[QWidget] = (),
    ) -> bool:
        """焦点位于即将移除、隐藏或禁用的控件内时，将焦点迁移至逻辑相邻或概览页兜底控件。"""
        losing_list = [losing] if isinstance(losing, QWidget) else list(losing)
        if not any(self._is_focus_within(w) for w in losing_list):
            return False
        exclude: set[QWidget] = set(losing_list)
        exclude.update(extra_exclude)
        target = self._pick_focus_target(candidates, exclude=exclude)
        if target is not None:
            target.setFocus(Qt.FocusReason.OtherFocusReason)
            return True
        return False

    @staticmethod
    def _reorder_layout_widgets(
        layout: QVBoxLayout,
        widgets: Sequence[QWidget],
        *,
        start_idx: int = 0,
    ) -> None:
        """按目标顺序原地重排垂直布局中的控件，避免销毁重建导致键盘焦点丢失。"""
        for offset, widget in enumerate(widgets):
            target_idx = start_idx + offset
            cur_idx = layout.indexOf(widget)
            if cur_idx != target_idx:
                if cur_idx != -1:
                    layout.removeWidget(widget)
                layout.insertWidget(target_idx, widget)

    @staticmethod
    def _chain_tab_order(widgets: Sequence[QWidget | None]) -> None:
        ordered = [w for w in widgets if w is not None]
        for prev, curr in zip(ordered, ordered[1:], strict=False):
            if prev is not curr:
                QWidget.setTabOrder(prev, curr)

    def _sync_clients_tab_order(self) -> None:
        """保持「全部踢出」与可见观看者踢出按钮的 Tab 顺序与视觉顺序一致（WCAG G59）。"""
        widgets: list[QWidget | None] = [self._kick_all_btn]
        widgets.extend(row.kick_btn for row in self._client_rows if not row.kick_btn.isHidden())
        self._chain_tab_order(widgets)

    def set_clients(
        self,
        rows: Sequence[
            tuple[str, str, str, str, str, str, bool]
            | tuple[str, str, str, str, str, str, bool, str, str]
            | tuple[str, str, str, str, str, str, bool, str, str, str]
            | tuple[str, str, str, str, str, str, bool, str, str, str, bool, str]
        ],
    ) -> None:
        self._clients_count_pill.setText("%d 人在线" % len(rows))
        self._clients_count_pill.set_tone("online" if rows else "neutral")
        self._empty_clients_lbl.setVisible(not rows)
        will_enable_kick_all = bool(rows) and not self._kick_all_in_flight
        self._client_labels.clear()

        # 规范化每条观看者元组并按身份（member_id 或 legacy (name, addr)）分配无碰撞键
        specs: list[
            tuple[
                tuple[str, str, str, int],
                str,
                str,
                str,
                str,
                str,
                str,
                bool,
                str | None,
                str,
                str,
                bool,
                bool,
                str,
            ]
        ] = []
        seen_counts: dict[tuple[str, str, str], int] = {}
        for item in rows:
            if len(item) == 12:
                ext12 = cast(
                    tuple[str, str, str, str, str, str, bool, str, str, str, bool, str], item
                )
                name, addr, uptime, rate, total, quality, quality_ok = ext12[:7]
                tone: str | None = ext12[7]
                tooltip = ext12[8]
                mid = ext12[9].strip() if isinstance(ext12[9], str) else ""
                if mid:
                    self._client_labels[mid] = name or addr or mid
                kick_pending = bool(mid and mid in self._kicking_members)
                sharing = bool(ext12[10])
                watch_source = ext12[11]
            elif len(item) == 10:
                ext10 = cast(tuple[str, str, str, str, str, str, bool, str, str, str], item)
                name, addr, uptime, rate, total, quality, quality_ok = ext10[:7]
                tone = ext10[7]
                tooltip = ext10[8]
                mid = ext10[9].strip() if isinstance(ext10[9], str) else ""
                if mid:
                    self._client_labels[mid] = name or addr or mid
                kick_pending = bool(mid and mid in self._kicking_members)
                sharing = False
                watch_source = "local"
            elif len(item) == 9:
                ext9 = cast(tuple[str, str, str, str, str, str, bool, str, str], item)
                name, addr, uptime, rate, total, quality, quality_ok = ext9[:7]
                tone = ext9[7]
                tooltip = ext9[8]
                mid = ""
                kick_pending = False
                sharing = False
                watch_source = "local"
            else:
                name, addr, uptime, rate, total, quality, quality_ok = item[:7]
                tone = None
                tooltip = ""
                mid = ""
                kick_pending = False
                sharing = False
                watch_source = "local"

            base_key = ("id", mid, "") if mid else ("legacy", name, addr)
            occ = seen_counts.get(base_key, 0)
            seen_counts[base_key] = occ + 1
            row_key = (base_key[0], base_key[1], base_key[2], occ)
            specs.append(
                (
                    row_key,
                    name,
                    addr,
                    uptime,
                    rate,
                    total,
                    quality,
                    quality_ok,
                    tone,
                    tooltip,
                    mid,
                    kick_pending,
                    sharing,
                    watch_source,
                )
            )

        new_keys = [spec[0] for spec in specs]
        new_key_set = set(new_keys)
        stale_keys = [k for k in self._client_row_order if k not in new_key_set]
        stale_rows = [
            self._client_rows_by_key[k] for k in stale_keys if k in self._client_rows_by_key
        ]

        # 阶段 1：创建新观看者行并先初始化/排布，保证后续焦点迁移时相邻兄弟控件已可见且可用
        new_rows: list[ClientMetricRow] = []
        created_keys: set[tuple[str, str, str, int]] = set()
        for spec in specs:
            (
                row_key,
                name,
                addr,
                uptime,
                rate,
                total,
                quality,
                quality_ok,
                tone,
                tooltip,
                mid,
                kick_pending,
                sharing,
                watch_source,
            ) = spec
            existing = self._client_rows_by_key.get(row_key)
            if existing is None:
                widget = ClientMetricRow(self)
                widget.kick_requested.connect(self._on_kick_client)
                widget.update_data(
                    name,
                    addr,
                    uptime,
                    rate,
                    total,
                    quality,
                    quality_ok,
                    tone=tone,
                    tooltip=tooltip,
                    member_id=mid,
                    kick_pending=kick_pending,
                    sharing=sharing,
                    watch_source=watch_source,
                )
                widget.setVisible(True)
                self._client_rows_by_key[row_key] = widget
                created_keys.add(row_key)
            else:
                widget = existing
                if widget.isHidden():
                    widget.setVisible(True)
            new_rows.append(widget)

        order_changed = new_keys != self._client_row_order
        if order_changed:
            # 索引 0 保留给 self._empty_clients_lbl，在线观看者行紧随其后排列
            self._reorder_layout_widgets(self._clients_box, new_rows, start_idx=1)

        # 预计算本次更新中即将禁用/隐藏踢出按钮的行与 _kick_all_btn，避免把焦点迁入即将失焦控件
        will_disable_targets: list[QWidget] = []
        if not will_enable_kick_all:
            will_disable_targets.append(self._kick_all_btn)
        for row_widget, spec in zip(new_rows, specs, strict=True):
            mid = spec[10]
            kick_pending = spec[11]
            if not (bool(mid) and not kick_pending):
                will_disable_targets.append(row_widget)

        # 阶段 2：原地更新已有行；若聚焦行的踢出按钮即将禁用或隐藏，先迁移焦点
        kick_btn_structure_changed = bool(created_keys)
        for idx, spec in enumerate(specs):
            (
                row_key,
                name,
                addr,
                uptime,
                rate,
                total,
                quality,
                quality_ok,
                tone,
                tooltip,
                mid,
                kick_pending,
                sharing,
                watch_source,
            ) = spec
            if row_key in created_keys:
                continue
            widget = self._client_rows_by_key[row_key]
            had_visible_kick = not widget.kick_btn.isHidden()
            will_have_enabled_kick = bool(mid) and not kick_pending
            if not will_have_enabled_kick and self._is_focus_within(widget):
                sib_candidates: list[QWidget | None] = [
                    *new_rows[idx + 1 :],
                    *reversed(new_rows[:idx]),
                    self._kick_all_btn,
                ]
                self._relocate_focus_if_within(
                    widget,
                    sib_candidates,
                    extra_exclude=will_disable_targets,
                )
            widget.update_data(
                name,
                addr,
                uptime,
                rate,
                total,
                quality,
                quality_ok,
                tone=tone,
                tooltip=tooltip,
                member_id=mid,
                kick_pending=kick_pending,
                sharing=sharing,
                watch_source=watch_source,
            )
            if had_visible_kick != (not widget.kick_btn.isHidden()):
                kick_btn_structure_changed = True

        # 阶段 3：淘汰已离开的观看者行；若焦点在待移除行内，先按原位置迁移至相邻可用行或兜底按钮
        if stale_rows:
            focused_old_idx: int | None = None
            for stale_key in stale_keys:
                stale_row = self._client_rows_by_key.get(stale_key)
                if stale_row is not None and self._is_focus_within(stale_row):
                    try:
                        focused_old_idx = self._client_row_order.index(stale_key)
                    except ValueError:
                        focused_old_idx = 0
                    break
            if focused_old_idx is not None:
                stale_candidates: list[QWidget | None] = [
                    *new_rows[focused_old_idx:],
                    *reversed(new_rows[:focused_old_idx]),
                    self._kick_all_btn,
                ]
                self._relocate_focus_if_within(
                    stale_rows,
                    stale_candidates,
                    extra_exclude=will_disable_targets,
                )
            for stale_key in stale_keys:
                stale_row = self._client_rows_by_key.pop(stale_key, None)
                if stale_row is not None:
                    stale_row.setVisible(False)
                    self._clients_box.removeWidget(stale_row)
                    stale_row.deleteLater()

        # 阶段 4：若「全部踢出」即将禁用且正持有焦点，先迁移焦点再禁用
        if not will_enable_kick_all and self._is_focus_within(self._kick_all_btn):
            self._relocate_focus_if_within(
                self._kick_all_btn,
                new_rows,
                extra_exclude=will_disable_targets,
            )
        self._kick_all_btn.setEnabled(will_enable_kick_all)

        self._client_row_order = new_keys
        self._client_rows = new_rows
        if order_changed or kick_btn_structure_changed or stale_rows:
            self._sync_clients_tab_order()

    def append_log(self, line: str) -> None:
        self._log_view.appendPlainText(line)

    def set_status(self, msg: str, *, error: bool = False) -> None:
        self._status_lbl.set_message(msg, error=error)

    # ------------------------- 定时同步 HostRuntime -------------------------

    @staticmethod
    def _format_server_status(snap: dict[str, Any]) -> tuple[str, str]:
        """根据监听绑定地址、连接模式与隧道状态生成顶栏状态文本与语义状态。"""
        err = snap.get("startup_error")
        if err:
            return "启动失败 · %s" % err, "error"
        if not snap.get("server_up"):
            if snap.get("server_stopped"):
                return "服务已停止", "offline"
            return "正在启动监听…", "busy"
        bound_addr = str(snap.get("bound_addr") or "127.0.0.1")
        port = snap.get("port", 5700)
        frp_running = bool(snap.get("frp_running", False))
        mode = str(snap.get("connection_mode") or "local")
        if not is_loopback_host(bound_addr):
            return "局域网就绪 · %s:%s" % (bound_addr, port), "ok"
        if frp_running:
            return "隧道就绪 · %s:%s" % (bound_addr, port), "ok"
        if mode == "frp":
            return "仅本机（隧道未启动）· %s:%s" % (bound_addr, port), "warn"
        return "仅本机测试 · %s:%s" % (bound_addr, port), "local"

    def _on_poll(self) -> None:
        if self._log_handler is not None:
            for rec in self._log_handler.drain(40):
                self.append_log(_LOG_FMT.format(rec))
        if self.runtime is None:
            return
        snap = self.runtime.get_snapshot()
        srv_text, srv_state = self._format_server_status(snap)
        self.set_server_status(srv_text, srv_state)
        self._sync_server_controls(snap)

        local_paused = bool(snap.get("local_paused", False))
        if local_paused != self._local_paused:
            self._apply_pause_ui_state(local_paused, announce=True)

        perf: dict[str, Any] = snap.get("perf", {})
        if local_paused:
            self.set_perf_text("已暂停共享", "busy")
        else:
            fps = float(perf.get("send_fps", 0.0))
            kbps = float(perf.get("egress_bps", 0)) / 8192.0
            codec_name = str(perf.get("codec_name") or "待机")
            self.set_perf_text(
                "%.0ffps · %s · %s" % (fps, _format_rate(kbps), codec_name),
                "online" if fps > 0 else "neutral",
            )

        net = snap.get("net_status", {})
        self._apply_net_status_snapshot(net if isinstance(net, dict) else {})

        if not self._frp_toggle_in_flight:
            self.set_frp_status(bool(snap.get("frp_running", False)))
        self.set_cert_fingerprint(str(snap.get("cert_fingerprint") or ""))
        self._refresh_connection_guidance(snap=snap)

        cap_status = str(perf.get("capture_status") or "")
        self._capture_warn_lbl.setText(cap_status)
        self._capture_warn_frame.setVisible(bool(cap_status))
        if cap_status != self._last_capture_window_status:
            prev_cap_status = self._last_capture_window_status
            self._last_capture_window_status = cap_status
            if cap_status:
                win_state = str(perf.get("capture_window_state") or "")
                self.set_status(cap_status, error=(win_state in ("closed", "invalid")))
            elif prev_cap_status:
                self.set_status("目标窗口已恢复，采集继续运行")

        rows: list[tuple[str, str, str, str, str, str, bool, str, str, str, bool, str]] = []
        for cli in snap.get("clients", []):
            name = str(cli.get("username") or "匿名")
            addr = str(cli.get("addr") or "")
            up = _format_uptime(float(cli.get("uptime_s", 0.0)))
            rate = _format_rate(float(cli.get("rate_kbps", 0.0)))
            total = _format_mb(float(cli.get("total_mb", 0.0)))
            drops = int(cli.get("dropped_frames", 0) or 0)
            raw_fb = cli.get("fb")
            fb = raw_fb if isinstance(raw_fb, QualityFeedback) else None
            qual, ok, tone, tooltip = _format_viewer_health(drops, fb)
            member_id = str(cli.get("member_id") or "")
            sharing = bool(cli.get("sharing", False))
            watch_source = str(cli.get("watch_source") or "local")
            rows.append(
                (
                    name,
                    addr,
                    up,
                    rate,
                    total,
                    qual,
                    ok,
                    tone,
                    tooltip,
                    member_id,
                    sharing,
                    watch_source,
                )
            )
        self.set_clients(rows)

    # ------------------------- 表单交互动作 -------------------------

    def _current_connection_mode(self) -> str:
        data = self._conn_mode_combo.currentData()
        if isinstance(data, str) and data in ("local", "lan", "frp"):
            return data
        return "local"

    def _set_connection_mode_ui(self, mode: str) -> None:
        idx = self._conn_mode_combo.findData(mode)
        if idx >= 0 and self._conn_mode_combo.currentIndex() != idx:
            self._conn_mode_combo.setCurrentIndex(idx)

    def _set_listen_controls_enabled(self, enabled: bool) -> None:
        self._conn_mode_combo.setEnabled(enabled)
        self._port_spin.setEnabled(enabled)
        self._apply_listen_btn.setEnabled(enabled)
        self._warn_enable_lan_btn.setEnabled(enabled)
        self._frp_align_port_btn.setEnabled(enabled)

    def _submit_config_save(
        self,
        ok_msg: str,
        err_msg: str,
        *,
        section: str = "host",
        after_save: Callable[[], None] | None = None,
        snapshot_in_worker: bool = False,
    ) -> concurrent.futures.Future[bool] | None:
        """在主线程深拷贝配置快照并投递至单线程串行写盘执行器，避免竞态丢更新。"""
        if self.runtime is None or self._shutting_down:
            return None
        runtime = self.runtime
        cfg_snapshot = None if snapshot_in_worker else copy.deepcopy(runtime.cfg)
        with self._config_io_lock:
            self._pending_config_saves += 1

        def _work() -> bool:
            ok = False
            try:
                to_save = copy.deepcopy(runtime.cfg) if cfg_snapshot is None else cfg_snapshot
                ok = bool(save_config(to_save, section))
                if after_save is not None:
                    after_save()
            except Exception as exc:
                get_logger().warning("后台保存共享端配置失败: %s", exc)
                ok = False
            finally:
                with self._config_io_lock:
                    if self._pending_config_saves > 0:
                        self._pending_config_saves -= 1
            if not self._shutting_down and (ok_msg or err_msg):
                try:
                    self.sig_config_save_done.emit(ok, ok_msg, err_msg)
                except RuntimeError:
                    pass
            return ok

        try:
            return self._config_executor.submit(_work)
        except RuntimeError:
            with self._config_io_lock:
                if self._pending_config_saves > 0:
                    self._pending_config_saves -= 1
            return None

    def _on_config_save_done(self, ok: bool, ok_msg: str, err_msg: str) -> None:
        if self._shutting_down:
            return
        if ok:
            if ok_msg:
                self.set_status(ok_msg, error=False)
        elif err_msg:
            self.set_status(err_msg, error=True)

    def _refresh_lan_ip_options(self) -> None:
        port = int(self._port_spin.value())
        prev_ip = self._lan_ip_combo.currentData()
        self._lan_ip_combo.blockSignals(True)
        try:
            self._lan_ip_combo.clear()
            for ip in self._detected_lan_ips:
                self._lan_ip_combo.addItem("%s:%d" % (ip, port), ip)
            if isinstance(prev_ip, str) and prev_ip:
                idx = self._lan_ip_combo.findData(prev_ip)
                if idx >= 0:
                    self._lan_ip_combo.setCurrentIndex(idx)
        finally:
            self._lan_ip_combo.blockSignals(False)
        has_ips = bool(self._detected_lan_ips)
        self._lan_ip_combo.setVisible(has_ips)
        self._lan_ip_combo_lbl.setVisible(has_ips)

    def _on_port_spin_changed(self, _value: int) -> None:
        self._refresh_lan_ip_options()

    def _on_public_addr_changed(self, text: str) -> None:
        if not self._syncing_public_addr and self._frp_public_addr_in.text() != text:
            self._syncing_public_addr = True
            try:
                self._frp_public_addr_in.setText(text)
            finally:
                self._syncing_public_addr = False
        if self._loading_forms:
            return
        self._refresh_connection_guidance()

    def _on_frp_public_addr_changed(self, text: str) -> None:
        if not self._syncing_public_addr and self._public_addr_in.text() != text:
            self._syncing_public_addr = True
            try:
                self._public_addr_in.setText(text)
            finally:
                self._syncing_public_addr = False
        if self._loading_forms:
            return
        self._refresh_connection_guidance()

    def _on_toggle_log_drawer(self, checked: bool) -> None:
        expanded = bool(checked)
        self._log_view.setVisible(expanded)
        self._log_frame_lay.setContentsMargins(14, 8 if expanded else 6, 14, 10 if expanded else 6)
        self._log_toggle_btn.setText("▾ 收起日志" if expanded else "▸ 展开日志")
        acc_name = "收起运行日志" if expanded else "展开运行日志"
        if acc_name != self._log_toggle_btn.accessibleName():
            self._log_toggle_btn.setAccessibleName(acc_name)
            get_announcer().notify_name_changed(self._log_toggle_btn)

    def _refresh_detected_lan_ip(self) -> str | None:
        if self._lan_probe_in_flight or self._shutting_down:
            return self._detected_lan_ip
        self._lan_probe_in_flight = True
        if not self._detected_lan_ips:
            self._lan_ip_lbl.setText("正在检测本机局域网 IP…")

        def _work() -> None:
            ips: list[str] = []
            try:
                if detect_lan_ipv4 is _SERVER_DETECT_LAN_IPV4:
                    ips = detect_lan_ipv4_list()
                else:
                    single = detect_lan_ipv4()
                    ips = [single] if isinstance(single, str) and single else []
            except Exception:
                ips = []
            if not self._shutting_down:
                try:
                    self.sig_lan_ip_detected.emit(ips)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._lan_probe_in_flight = False
        return self._detected_lan_ip

    def _on_lan_ip_detected(self, lan_ip_obj: object) -> None:
        self._lan_probe_in_flight = False
        if self._shutting_down:
            return
        if isinstance(lan_ip_obj, list):
            ips = [x for x in lan_ip_obj if isinstance(x, str) and x]
        elif isinstance(lan_ip_obj, str) and lan_ip_obj:
            ips = [lan_ip_obj]
        else:
            ips = []
        self._detected_lan_ips = ips
        self._detected_lan_ip = ips[0] if ips else None
        self._refresh_lan_ip_options()
        if self._detected_lan_ip:
            if len(ips) > 1:
                self._lan_ip_lbl.setText("检测到 %d 个局域网 IP：" % len(ips))
            else:
                self._lan_ip_lbl.setText("检测到本机局域网 IP：%s" % self._detected_lan_ip)
            self._fill_lan_btn.setEnabled(True)
        else:
            self._lan_ip_lbl.setText("未检测到局域网 IPv4（可手动填写）")
            self._fill_lan_btn.setEnabled(True)

        want_fill = self._pending_fill_lan
        want_fill_save = self._pending_fill_lan_and_save
        self._pending_fill_lan = False
        self._pending_fill_lan_and_save = False
        if want_fill or want_fill_save:
            if not self._detected_lan_ip:
                if want_fill:
                    self.set_status("未检测到可用的局域网 IPv4 地址，请手动填写", error=True)
                return
            addr = "%s:%d" % (self._detected_lan_ip, int(self._port_spin.value()))
            self._public_addr_in.setText(addr)
            self._hide_invite_warning()
            if want_fill_save and self.runtime is not None:
                self._save_room_info(update_status_on_ok=False)
            if want_fill:
                self.set_status("已填入局域网地址：%s" % addr)

    def _sync_listen_controls(self) -> None:
        if self.runtime is None:
            return
        self._loading_forms = True
        try:
            _listen_host, listen_port, _bind_all = listen_target(self.runtime.cfg)
            mode = normalize_connection_mode(self.runtime.cfg)
            self._set_connection_mode_ui(mode)
            self._port_spin.setValue(listen_port)
        finally:
            self._loading_forms = False
        self._refresh_lan_ip_options()
        self._refresh_connection_guidance()

    def _apply_listen_target(
        self,
        target_host: str,
        target_port: int,
        *,
        connection_mode: str | None = None,
        on_success: Callable[[], None] | None = None,
        announce_status: bool = True,
    ) -> bool:
        if self.runtime is None:
            fake_snap = {
                "server_up": True,
                "bound_addr": target_host,
                "port": target_port,
                "frp_running": bool(self._last_frp_running),
                "connection_mode": connection_mode or self._current_connection_mode(),
            }
            text, state = self._format_server_status(fake_snap)
            self.set_server_status(text, state)
            if announce_status:
                self.set_status("已切换监听目标为 %s:%d" % (target_host, target_port))
            self._refresh_connection_guidance(snap=fake_snap)
            if on_success is not None:
                on_success()
            return True
        if self._rebind_in_flight or self._shutting_down:
            return False
        runtime = self.runtime
        self._rebind_in_flight = True
        self._rebind_announce_status = announce_status
        self._rebind_followup = on_success
        self._set_listen_controls_enabled(False)
        if announce_status:
            self.set_status("正在切换监听目标至 %s:%d…" % (target_host, target_port))

        def _work() -> None:
            ok = False
            msg = ""
            snap: dict[str, Any] = {}
            try:
                if connection_mode is not None and isinstance(runtime, HostRuntime):
                    ok, msg = runtime.rebind_listener(
                        target_host, target_port, connection_mode=connection_mode
                    )
                else:
                    ok, msg = runtime.rebind_listener(target_host, target_port)
                snap = runtime.get_snapshot()
            except Exception as exc:
                ok = False
                msg = "切换监听失败：%s" % exc
                try:
                    snap = runtime.get_snapshot()
                except Exception:
                    snap = {}
            if not self._shutting_down:
                try:
                    self.sig_rebind_done.emit(target_host, target_port, ok, msg, snap)
                except RuntimeError:
                    pass

        try:
            self._config_executor.submit(_work)
            return True
        except RuntimeError:
            self._rebind_in_flight = False
            self._rebind_followup = None
            self._set_listen_controls_enabled(True)
            return False

    def _on_rebind_done(
        self,
        target_host: str,
        target_port: int,
        ok: bool,
        msg: str,
        snap_obj: object,
    ) -> None:
        self._rebind_in_flight = False
        announce_status = self._rebind_announce_status
        self._rebind_announce_status = True
        self._set_listen_controls_enabled(True)
        followup = self._rebind_followup
        self._rebind_followup = None
        if self._shutting_down:
            return
        self._sync_listen_controls()
        snap = snap_obj if isinstance(snap_obj, dict) else {}
        self._sync_server_controls(snap if snap else None)
        err = snap.get("startup_error")
        if err:
            self.set_server_status("启动失败 · %s" % err, "error")
        elif ok and snap.get("server_up"):
            srv_text, srv_state = self._format_server_status(snap)
            self.set_server_status(srv_text, srv_state)
        elif not ok:
            self.set_server_status("重绑失败 · %s" % msg, "error")
        if announce_status or not ok:
            self.set_status(msg, error=not ok)
        if ok:
            if (
                self._pending_frp_local_port is not None
                and self._pending_frp_local_port == target_port
            ):
                self._pending_frp_local_port = None
                self._frp_port_warn_frame.setVisible(False)
            if target_host in ("0.0.0.0", "::"):
                self._hide_invite_warning()
            self._refresh_connection_guidance(snap=snap)
            if followup is not None:
                followup()

    def _on_conn_mode_changed(self, _index: int) -> None:
        if self._loading_forms:
            return
        mode = self._current_connection_mode()
        if mode == "lan":
            self._refresh_detected_lan_ip()
        if mode != "frp":
            self._reset_net_status()
        self._hide_invite_warning()
        self._on_apply_listen()
        self._refresh_connection_guidance()

    def _on_apply_listen(self) -> None:
        mode = self._current_connection_mode()
        target_host = "0.0.0.0" if mode == "lan" else "127.0.0.1"
        target_port = int(self._port_spin.value())
        self._apply_listen_target(target_host, target_port, connection_mode=mode)

    def _on_fill_lan_addr(self) -> None:
        selected_ip = self._lan_ip_combo.currentData()
        lan_ip = (
            selected_ip if isinstance(selected_ip, str) and selected_ip else self._detected_lan_ip
        )
        if not lan_ip:
            self._pending_fill_lan = True
            self._refresh_detected_lan_ip()
            self.set_status("正在检测本机局域网 IP…")
            return
        addr = "%s:%d" % (lan_ip, int(self._port_spin.value()))
        self._public_addr_in.setText(addr)
        self._hide_invite_warning()
        self._refresh_connection_guidance()
        self.set_status("已填入局域网地址：%s" % addr)

    def _hide_invite_warning(self) -> None:
        self._warn_banner_source = ""
        self._invite_warn_frame.setVisible(False)
        self._warn_copy_local_btn.setVisible(False)

    def _show_invite_warning(
        self,
        message: str,
        *,
        show_lan_btn: bool = True,
        show_frp_btn: bool = True,
        show_local_copy_btn: bool = False,
        source: str = "copy",
        switch_to_overview: bool = True,
    ) -> None:
        self._warn_banner_source = source
        self._invite_warn_lbl.setText(message)
        self._warn_enable_lan_btn.setVisible(show_lan_btn)
        self._warn_open_frp_btn.setVisible(show_frp_btn)
        self._warn_copy_local_btn.setVisible(show_local_copy_btn)
        self._invite_warn_frame.setVisible(True)
        get_announcer().announce(self._invite_warn_lbl, message, urgency="assertive")
        if switch_to_overview:
            self._select_page(0)

    def _refresh_connection_guidance(self, snap: dict[str, Any] | None = None) -> None:
        """同步模式引导区（局域网 IP 辅助 / SakuraFrp 引导）与实时绑定冲突检测。"""
        mode = self._current_connection_mode()
        addr = self._public_addr_in.text().strip()
        if snap is not None:
            bound_addr = str(snap.get("bound_addr") or "127.0.0.1")
            frp_running = bool(snap.get("frp_running", False))
        elif self.runtime is not None:
            bound_addr = str(
                getattr(self.runtime, "bound_addr", "") or listen_target(self.runtime.cfg)[0]
            )
            frp_running = bool(self.runtime.frp.is_running())
        else:
            bound_addr = "0.0.0.0" if mode == "lan" else "127.0.0.1"
            frp_running = bool(self._last_frp_running)

        show_frp_controls = (mode == "frp") or frp_running
        self._probe_btn.setVisible(show_frp_controls)
        self._net_pill.setVisible(show_frp_controls)
        self._frp_pill.setVisible(show_frp_controls)

        self._lan_helper_frame.setVisible(mode == "lan")
        show_frp_helper = mode == "frp" and (not frp_running or not addr)
        if show_frp_helper:
            if not frp_running and not addr:
                msg = "当前为 SakuraFrp 穿透模式，但隧道尚未启动且公网地址为空。请前往「内网穿透」页配置并启动隧道。"
            elif not frp_running:
                msg = "当前为 SakuraFrp 穿透模式，但隧道尚未启动。请前往「内网穿透」页启动隧道后再邀请好友。"
            else:
                msg = "当前为 SakuraFrp 穿透模式，但尚未填写公网地址。请前往「内网穿透」页导入或填写公网地址。"
            self._frp_helper_lbl.setText(msg)
        self._frp_helper_frame.setVisible(show_frp_helper)

        mismatch = bool(
            addr and is_private_lan_addr(addr) and is_loopback_host(bound_addr) and not frp_running
        )
        if mismatch:
            mismatch_msg = (
                "检测到监听不匹配：当前地址（%s）为局域网 IP，但共享端仅监听本机回环（%s）且隧道未启动，"
                "局域网队友将无法连接。请点击下方按钮一键切换为局域网模式（0.0.0.0）。"
                % (addr, bound_addr)
            )
            if (
                self._warn_banner_source != "mismatch"
                or self._invite_warn_lbl.text() != mismatch_msg
                or self._invite_warn_frame.isHidden()
            ):
                self._show_invite_warning(
                    mismatch_msg,
                    show_lan_btn=True,
                    show_frp_btn=False,
                    show_local_copy_btn=False,
                    source="mismatch",
                    switch_to_overview=False,
                )
        elif self._warn_banner_source == "mismatch":
            self._hide_invite_warning()

    def _on_quick_enable_lan(self) -> None:
        port = int(self._port_spin.value())

        def _after_rebind() -> None:
            cur_addr = self._public_addr_in.text().strip()
            if not cur_addr or is_loopback_addr(cur_addr):
                if self._detected_lan_ip:
                    self._public_addr_in.setText("%s:%d" % (self._detected_lan_ip, port))
                else:
                    self._pending_fill_lan_and_save = True
                    self._refresh_detected_lan_ip()
            if self.runtime is not None:
                self._save_room_info(update_status_on_ok=False)
            self._hide_invite_warning()
            self._refresh_connection_guidance()
            self.set_status("已切换为局域网模式（0.0.0.0:%d），现在可以复制 CP3 邀请码" % port)

        self._loading_forms = True
        try:
            self._set_connection_mode_ui("lan")
        finally:
            self._loading_forms = False
        self._reset_net_status()
        self._refresh_detected_lan_ip()
        self._apply_listen_target("0.0.0.0", port, connection_mode="lan", on_success=_after_rebind)

    def _read_runtime_cert_fp(self) -> str:
        """安全读取运行中主机的 TLS 证书指纹（兼容未实现该方法的测试桩对象）。"""
        if self.runtime is None:
            return ""
        getter = getattr(self.runtime, "get_cert_fingerprint", None)
        if not callable(getter):
            return ""
        raw = getter()
        return raw.strip() if isinstance(raw, str) else ""

    def set_cert_fingerprint(self, raw_fp: str) -> None:
        """同步展示当前主机 TLS 证书的格式化 SHA-256 指纹（不变时不重置选区）。"""
        raw = raw_fp.strip() if isinstance(raw_fp, str) else ""
        if raw:
            try:
                formatted = format_fingerprint(raw)
            except ValueError:
                formatted = raw
        else:
            formatted = ""
        if formatted == self._cert_fp_formatted and self._overview_fp_in.text() == formatted:
            return
        self._cert_fp_formatted = formatted
        self._overview_fp_in.setText(formatted)
        self._overview_fp_in.setCursorPosition(0)
        self._auth_fp_in.setText(formatted)
        self._auth_fp_in.setCursorPosition(0)
        has_fp = bool(formatted)
        self._overview_copy_fp_btn.setEnabled(has_fp)
        self._auth_copy_fp_btn.setEnabled(has_fp)

    def _on_copy_cert_fingerprint(self) -> None:
        if not self._cert_fp_formatted and self.runtime is not None:
            self.set_cert_fingerprint(self._read_runtime_cert_fp())
        if not self._cert_fp_formatted:
            self.set_status("主机 TLS 证书指纹尚未就绪", error=True)
            return
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(self._cert_fp_formatted)
        msg = "已复制主机 TLS 证书 SHA-256 指纹"
        self.set_status(msg, error=False)
        get_announcer().announce(self._status_lbl, msg, urgency="polite")

    def _on_copy_local_test_invite(self) -> None:
        port = int(self._port_spin.value())
        local_addr = format_addr("127.0.0.1", port)
        room = self._room_name_in.text().strip()
        cert_fp = self._read_runtime_cert_fp()
        try:
            code = make_invite(local_addr, room_name=room, cert_fp=cert_fp)
        except InviteError as exc:
            self.set_status("无法生成本机测试邀请码：%s" % exc, error=True)
            return
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(code)
        self._hide_invite_warning()
        warn_msg = (
            "已复制仅限本机测试的 CP3 邀请码（%s），仅本机可连接，其他设备无法加入" % local_addr
        )
        self.set_status(warn_msg, error=False)
        get_announcer().announce(self._status_lbl, warn_msg, urgency="polite")

    def _on_copy_invite(self) -> None:
        if self.runtime is not None:
            self._save_room_info(update_status_on_ok=False)
        mode = self._current_connection_mode()
        addr = self._public_addr_in.text().strip()
        room = self._room_name_in.text().strip()
        cert_fp = self._read_runtime_cert_fp()
        if not addr:
            if mode == "local":
                self._show_invite_warning(
                    "当前处于「本机测试」模式（仅监听 127.0.0.1）且未填写外部地址，未自动复制邀请码。"
                    "如需邀请队友，请切换为局域网模式或前往 SakuraFrp 配置公网地址；如仅在本机预览，可点击下方复制仅本机测试码。",
                    show_lan_btn=True,
                    show_frp_btn=True,
                    show_local_copy_btn=True,
                )
                self.set_status(
                    "本机测试模式未自动复制 127.0.0.1 邀请码，请选择局域网/穿透或显式复制本机测试码",
                    error=True,
                )
            elif mode == "lan":
                self._show_invite_warning(
                    "当前处于「局域网」模式，尚未填写本机局域网地址。"
                    "请点击「填入局域网地址」选择本机私网 IP，或手动填写局域网 IP:端口 后再复制。",
                    show_lan_btn=False,
                    show_frp_btn=False,
                    show_local_copy_btn=False,
                )
                self.set_status("请先填入局域网地址，再复制 CP3 邀请码", error=True)
            else:
                self._show_invite_warning(
                    "当前处于「SakuraFrp 穿透」模式，尚未填写公网地址。"
                    "请前往「内网穿透 (SakuraFrp)」页面导入配置并启动隧道。",
                    show_lan_btn=False,
                    show_frp_btn=True,
                    show_local_copy_btn=False,
                )
                self.set_status(
                    "请先配置并启动 SakuraFrp 隧道及公网地址，再复制 CP3 邀请码", error=True
                )
            return
        try:
            parsed_host, _parsed_port = parse_addr(addr)
            code = make_invite(addr, room_name=room, cert_fp=cert_fp)
        except (ValueError, InviteError) as exc:
            self.set_status("无法生成邀请码：%s" % exc, error=True)
            return
        if is_loopback_addr(addr):
            if mode == "local" and is_loopback_host(parsed_host):
                cb = QGuiApplication.clipboard()
                if cb is not None:
                    cb.setText(code)
                self._hide_invite_warning()
                warn_msg = (
                    "已复制仅限本机测试的 CP3 邀请码（%s），仅本机可连接，其他设备无法加入" % addr
                )
                self.set_status(warn_msg, error=False)
                get_announcer().announce(self._status_lbl, warn_msg, urgency="polite")
                return
            if mode == "lan":
                self._show_invite_warning(
                    "当前地址（%s）为本机回环或未指定地址，局域网队友无法连接。"
                    "请点击「填入局域网地址」选择本机私网 IPv4 地址后再复制。" % addr,
                    show_lan_btn=False,
                    show_frp_btn=False,
                    show_local_copy_btn=False,
                )
            elif mode == "frp":
                self._show_invite_warning(
                    "当前地址（%s）为本机回环或未指定地址，公网队友无法连接。"
                    "请前往「内网穿透 (SakuraFrp)」页面配置并填写隧道公网地址。" % addr,
                    show_lan_btn=False,
                    show_frp_btn=True,
                    show_local_copy_btn=False,
                )
            else:
                self._show_invite_warning(
                    "当前地址（%s）不是可连接的回环地址，请填写 127.0.0.1:<端口> 或切换局域网/穿透模式。"
                    % addr,
                    show_lan_btn=True,
                    show_frp_btn=True,
                    show_local_copy_btn=True,
                )
            self.set_status(
                "已阻止复制本机回环地址邀请码（%s），请改用局域网或公网地址" % addr, error=True
            )
            return

        if self.runtime is not None:
            cur_listen = str(
                getattr(self.runtime, "bound_addr", "") or listen_target(self.runtime.cfg)[0]
            )
            listen_is_loopback = is_loopback_host(cur_listen)
            frp_running = bool(self.runtime.frp.is_running())
        else:
            cur_listen = "0.0.0.0" if mode == "lan" else "127.0.0.1"
            listen_is_loopback = mode != "lan"
            frp_running = bool(self._last_frp_running)

        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(code)

        if is_private_lan_addr(addr) and listen_is_loopback and not frp_running:
            self._show_invite_warning(
                "当前地址（%s）是局域网地址，但服务仍仅监听本机回环（%s），局域网队友将无法连接。"
                "请点击下方按钮切换为局域网模式（0.0.0.0）。" % (addr, cur_listen),
                show_lan_btn=True,
                show_frp_btn=False,
                show_local_copy_btn=False,
                source="mismatch",
            )
            self.set_status(
                "已复制邀请码（%s），但服务仍仅监听 %s，局域网好友无法连入" % (addr, cur_listen),
                error=True,
            )
            return

        self._hide_invite_warning()
        self.set_status("已复制 CP3 邀请码（目标 %s）" % addr)

    def _save_room_info(self, *, update_status_on_ok: bool = True) -> None:
        if self.runtime is None:
            return
        runtime = self.runtime
        host = ensure_cfg_section(runtime.cfg, "host")
        frp = ensure_cfg_section(host, "frp")
        host["room_name"] = self._room_name_in.text().strip()
        frp["public_addr"] = self._public_addr_in.text().strip()

        def _after_save() -> None:
            broadcast = getattr(runtime, "broadcast_room_state", None)
            if callable(broadcast):
                broadcast()

        self._submit_config_save(
            "房间信息已保存" if update_status_on_ok else "",
            "保存配置失败（请查看日志）",
            after_save=_after_save,
        )

    def _on_save_room_info(self) -> None:
        self._save_room_info(update_status_on_ok=True)

    def _on_probe_tunnel(self) -> None:
        if self.runtime is None:
            return
        self._save_room_info(update_status_on_ok=False)
        result = self.runtime.ensure_tunnel_selfcheck()
        if not result.started:
            self.set_status(result.message, error=True)
            return
        snap = self.runtime.get_snapshot()
        net = snap.get("net_status", {}) if isinstance(snap, dict) else {}
        if isinstance(net, dict) and net.get("state"):
            self._apply_net_status_snapshot(net)
        else:
            self._apply_net_status_snapshot({"state": "busy", "detail": result.message})
        self.set_status(result.message, error=False)

    def _on_save_video(self) -> None:
        if self.runtime is None:
            return
        runtime = self.runtime
        fps = int(self._fps_spin.value())
        scale = round(float(self._scale_spin.value()), 2)
        target_width = self._current_target_width()
        encoder = self._current_encoder_key()
        bitrate_kbps = int(self._br_spin.value())
        adaptive = bool(self._abr_chk.isChecked())

        update_video = getattr(runtime, "update_video", None)
        if callable(update_video):
            update_video(
                fps=fps,
                scale=scale,
                target_width=target_width,
                encoder=encoder,
                bitrate_kbps=bitrate_kbps,
                adaptive=adaptive,
                persist=False,
                apply_bitrate=False,
            )
        else:
            host = ensure_cfg_section(runtime.cfg, "host")
            codec = ensure_cfg_section(host, "codec")
            perf = ensure_cfg_section(host, "perf")
            host["fps"] = fps
            host["scale"] = scale
            codec["target_width"] = target_width
            codec["encoder"] = encoder
            codec["bitrate_kbps"] = bitrate_kbps
            perf["adaptive"] = adaptive
            with runtime.slot_lock:
                runtime.slot["fps"] = fps
                runtime.slot["scale"] = scale
                runtime.slot["target_width"] = target_width
                runtime.slot["encoder_sel"] = encoder

        apply_bitrate = getattr(runtime, "apply_target_bitrate", None)
        if callable(apply_bitrate) and encoder != "jpeg" and not self._shutting_down:
            try:
                self._worker_pool.submit(apply_bitrate)
            except RuntimeError:
                pass

        self._submit_config_save("画质与编码配置已保存", "画质配置写盘失败")

    def _on_apply_capture(self) -> None:
        if self.runtime is None:
            return
        mode = self._current_capture_mode()
        mon = self._mon_combo.currentIndex()
        raw_backend = self._backend_combo.currentData()
        backend = str(raw_backend) if isinstance(raw_backend, str) and raw_backend else "dxgi"
        region: dict[str, int] | None = None
        window_hwnd: int | None = None
        window_title = ""

        if mode == "window":
            raw_hwnd = self._win_combo.currentData()
            hwnd = int(raw_hwnd) if isinstance(raw_hwnd, int) else 0
            if hwnd <= 0:
                self.set_status("请先选择有效的目标窗口，或点击「刷新源列表」", error=True)
                return
            window_hwnd = hwnd
            window_title = self._win_combo.currentText()
            for win in self._windows:
                if win.hwnd == hwnd:
                    window_title = win.title
                    break
        elif mode == "region":
            w, h = int(self._reg_w.value()), int(self._reg_h.value())
            region = (
                {
                    "left": int(self._reg_x.value()),
                    "top": int(self._reg_y.value()),
                    "width": w,
                    "height": h,
                }
                if w > 0 and h > 0
                else None
            )

        self.runtime.update_capture(
            monitor=mon,
            region=region,
            backend=backend,
            window_hwnd=window_hwnd,
            window_title=window_title,
            persist=False,
        )
        self._capture_warn_frame.setVisible(False)
        self._last_capture_window_status = ""
        set_audio = getattr(self.runtime, "set_audio_enabled", None)
        if callable(set_audio):
            set_audio(bool(self._audio_en_chk.isChecked()), persist=False)
        if window_hwnd is not None:
            self._submit_config_save(
                "已热切换至窗口采集：%s" % window_title,
                "采集源已生效但配置未能写盘",
            )
        else:
            self._submit_config_save("采集源已热切换", "采集源已生效但配置未能写盘")

    def _on_audio_enabled_toggled(self, enabled: bool) -> None:
        if self._loading_forms or self.runtime is None:
            return
        flag = bool(enabled)
        set_audio = getattr(self.runtime, "set_audio_enabled", None)
        if callable(set_audio):
            set_audio(flag, persist=False)
        else:
            host = ensure_cfg_section(self.runtime.cfg, "host")
            audio_cfg = ensure_cfg_section(host, "audio")
            audio_cfg["enabled"] = flag
        self._submit_config_save(
            "系统音频共享已%s" % ("开启" if flag else "关闭"),
            "音频共享设置已生效但配置未能写盘",
        )

    def _on_reset_region(self) -> None:
        midx = self._capture_mode_combo.findData("monitor")
        if midx >= 0:
            self._capture_mode_combo.setCurrentIndex(midx)
        self._reg_x.setValue(0)
        self._reg_y.setValue(0)
        self._reg_w.setValue(0)
        self._reg_h.setValue(0)
        self._on_apply_capture()

    def _on_browse_frpc(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "选择 frpc.exe 可执行文件",
            self._frp_path_in.text().strip() or "",
            "SakuraFrp 客户端 (frpc.exe *.exe);;所有文件 (*)",
        )
        if selected:
            self._frp_path_in.setText(selected)
            self.set_status("已选择 frpc.exe 程序路径")

    def _on_open_frp_panel(self) -> None:
        if open_url(PANEL_URL):
            self.set_status("已在浏览器中打开 SakuraFrp 控制台")
        else:
            self.set_status("未能打开默认浏览器，请手动访问 %s" % PANEL_URL, error=True)

    def _on_paste_frpc_clipboard(self) -> None:
        cb = QGuiApplication.clipboard()
        raw = cb.text() if cb is not None else ""
        if not raw.strip():
            self.set_status("剪贴板为空，请先在 SakuraFrp 控制台复制隧道配置", error=True)
            return
        self._apply_frpc_config_text(raw, from_clipboard=True)

    def _on_import_frpc_config(self) -> None:
        raw = self._frp_paste_in.toPlainText()
        if not raw.strip():
            self.set_status("请先粘贴 frpc.ini 或 frpc.toml 配置内容", error=True)
            return
        self._apply_frpc_config_text(raw, from_clipboard=False)

    def _apply_frpc_config_text(self, raw: str, *, from_clipboard: bool) -> None:
        try:
            parsed = parse_frpc_config(raw)
        except InviteError as exc:
            prefix = "解析剪贴板配置失败" if from_clipboard else "解析 frpc 配置失败"
            self.set_status("%s：%s" % (prefix, exc), error=True)
            return

        if parsed.token:
            self._frp_token_in.setText(parsed.token)
        if parsed.tunnel_ids:
            self._frp_tunnels_in.setText(parsed.tunnel_ids)
        if parsed.public_addr:
            self._frp_public_addr_in.setText(parsed.public_addr)
            self._public_addr_in.setText(parsed.public_addr)
            self._invite_warn_frame.setVisible(False)

        prev_mode = self._current_connection_mode()
        prev_host, current_port = (
            listen_target(self.runtime.cfg)[:2]
            if self.runtime is not None
            else ("0.0.0.0" if prev_mode == "lan" else "127.0.0.1", int(self._port_spin.value()))
        )
        self._loading_forms = True
        try:
            self._set_connection_mode_ui("frp")
        finally:
            self._loading_forms = False

        if self.runtime is not None:
            host = ensure_cfg_section(self.runtime.cfg, "host")
            frp = ensure_cfg_section(host, "frp")
            store_frp_token(frp, self._frp_token_in.text().strip())
            frp["tunnel_ids"] = self._frp_tunnels_in.text().strip()
            frp["public_addr"] = self._public_addr_in.text().strip()

        needs_rebind = prev_mode != "frp" or prev_host != "127.0.0.1"
        if needs_rebind:
            self._apply_listen_target(
                "127.0.0.1",
                current_port,
                connection_mode="frp",
                announce_status=False,
            )

        if self.runtime is not None:
            self._submit_config_save(
                "",
                "隧道配置写盘失败",
                snapshot_in_worker=needs_rebind,
            )

        # 导入成功后清空明文粘贴框，避免 token 长时间停留在可见输入框中。
        self._frp_paste_in.clear()
        self._refresh_connection_guidance()

        if parsed.local_port != current_port:
            self._pending_frp_local_port = parsed.local_port
            self._frp_port_warn_lbl.setText(
                "检测到 frpc 本地端口为 %d，与当前监听端口 %d 不一致，隧道将无法转发流量。"
                % (parsed.local_port, current_port)
            )
            self._frp_align_port_btn.setText("一键改为监听端口 %d 并生效" % parsed.local_port)
            self._frp_port_warn_frame.setVisible(True)
            self.set_status(
                "已导入 frpc 配置，但本地端口 %d 与当前监听端口 %d 不一致"
                % (parsed.local_port, current_port),
                error=True,
            )
            return

        self._pending_frp_local_port = None
        self._frp_port_warn_frame.setVisible(False)
        parts: list[str] = []
        if parsed.tunnel_ids:
            parts.append("隧道 %s" % parsed.tunnel_ids)
        if parsed.public_addr:
            parts.append("公网 %s" % parsed.public_addr)
        detail = " · ".join(parts) if parts else "参数已填充"
        self.set_status(sanitize_secret("已导入 frpc 配置（%s）" % detail, parsed.token))

    def _on_align_frp_port(self) -> None:
        if self._pending_frp_local_port is None:
            return
        target_port = self._pending_frp_local_port
        self._loading_forms = True
        try:
            self._set_connection_mode_ui("frp")
            self._port_spin.setValue(target_port)
        finally:
            self._loading_forms = False
        self._refresh_lan_ip_options()
        self._refresh_connection_guidance()

        def _after_align() -> None:
            self._pending_frp_local_port = None
            self._frp_port_warn_frame.setVisible(False)

        self._apply_listen_target(
            "127.0.0.1",
            target_port,
            connection_mode="frp",
            on_success=_after_align,
        )

    def _on_save_frp(self) -> None:
        if self.runtime is None:
            return
        host = ensure_cfg_section(self.runtime.cfg, "host")
        frp = ensure_cfg_section(host, "frp")
        raw_token = self._frp_token_in.text().strip()
        token_persisted = store_frp_token(frp, raw_token)
        frp["tunnel_ids"] = self._frp_tunnels_in.text().strip()
        frp["public_addr"] = self._frp_public_addr_in.text().strip()
        frp["frpc_path"] = self._frp_path_in.text().strip() or "frpc.exe"
        frp["auto_start"] = bool(self._frp_auto_chk.isChecked())
        ok_msg = (
            "隧道配置已保存（当前环境不支持 DPAPI，访问密钥仅本次运行有效，未明文落盘）"
            if raw_token and not token_persisted
            else "隧道配置已保存"
        )
        self._submit_config_save(ok_msg, "隧道配置写盘失败")

    def _on_toggle_frp(self) -> None:
        if self.runtime is None or self._frp_toggle_in_flight or self._shutting_down:
            return
        runtime = self.runtime
        token = self._frp_token_in.text().strip()
        tunnel_ids = self._frp_tunnels_in.text().strip()
        public_addr = self._frp_public_addr_in.text().strip()
        frpc_path = self._frp_path_in.text().strip() or "frpc.exe"
        auto_start = bool(self._frp_auto_chk.isChecked())

        host = ensure_cfg_section(runtime.cfg, "host")
        frp = ensure_cfg_section(host, "frp")
        store_frp_token(frp, token)
        frp["tunnel_ids"] = tunnel_ids
        frp["public_addr"] = public_addr
        frp["frpc_path"] = frpc_path
        frp["auto_start"] = auto_start
        save_future = self._submit_config_save("", "")

        self._frp_toggle_in_flight = True
        self._frp_toggle_btn.setEnabled(False)
        self.set_status(
            "正在停止内网穿透隧道…" if self._last_frp_running else "正在启动内网穿透隧道…"
        )

        def _work() -> None:
            running = False
            msg = ""
            is_error = False
            try:
                if save_future is not None:
                    save_future.result()

                if runtime.frp.is_running():
                    msg = runtime.frp.stop()
                    running = runtime.frp.is_running()
                    is_error = False
                else:
                    ok, msg = runtime.frp.start()
                    running = bool(ok)
                    is_error = not ok
            except Exception as exc:
                try:
                    running = runtime.frp.is_running()
                except Exception:
                    running = False
                msg = "切换隧道失败：%s" % exc
                is_error = True
            if not self._shutting_down:
                try:
                    self.sig_frp_toggle_done.emit(running, msg, is_error)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._frp_toggle_in_flight = False
            self._frp_toggle_btn.setEnabled(True)

    def _on_frp_toggle_done(self, running: bool, msg: str, is_error: bool) -> None:
        self._frp_toggle_in_flight = False
        self._frp_toggle_btn.setEnabled(True)
        if self._shutting_down:
            return
        self.set_status(msg, error=is_error)
        self.set_frp_status(running)
        if running:
            cur_mode = self._current_connection_mode()
            cur_host, cur_port = (
                listen_target(self.runtime.cfg)[:2]
                if self.runtime is not None
                else ("0.0.0.0" if cur_mode == "lan" else "127.0.0.1", int(self._port_spin.value()))
            )
            if cur_mode != "frp" or cur_host != "127.0.0.1":
                self._loading_forms = True
                try:
                    self._set_connection_mode_ui("frp")
                finally:
                    self._loading_forms = False
                self._apply_listen_target(
                    "127.0.0.1",
                    cur_port,
                    connection_mode="frp",
                    announce_status=False,
                )
        else:
            self._reset_net_status()
        self._refresh_connection_guidance()

    def _on_save_auth(self) -> None:
        if self.runtime is None:
            return
        host = ensure_cfg_section(self.runtime.cfg, "host")
        auth = ensure_cfg_section(host, "auth")
        auth["enabled"] = bool(self._auth_en_chk.isChecked())
        auth["allow_register"] = str(self._reg_policy_combo.currentData() or "closed")
        self._submit_config_save("账户准入策略已保存", "策略写盘失败")

    def _on_kick_client(self, member_id: str) -> None:
        if (
            self.runtime is None
            or self._shutting_down
            or not member_id
            or member_id in self._kicking_members
        ):
            return
        runtime = self.runtime
        label = self._client_labels.get(member_id, member_id)
        self._kicking_members.add(member_id)
        affected_rows: list[ClientMetricRow] = []
        for idx, row in enumerate(self._client_rows):
            if row.isVisible() and row._member_id == member_id:
                affected_rows.append(row)
                if self._is_focus_within(row):
                    candidates: list[QWidget | None] = [
                        *self._client_rows[idx + 1 :],
                        *reversed(self._client_rows[:idx]),
                        self._kick_all_btn,
                    ]
                    self._relocate_focus_if_within(row, candidates)
                row.set_kick_pending(True)
        self.set_status("正在将「%s」移出房间…" % label)

        def _work() -> None:
            ok = False
            err_msg = ""
            try:
                ok = runtime.kick_client(member_id)
            except Exception as exc:
                err_msg = "移出「%s」失败：%s" % (label, exc)
            if not self._shutting_down:
                try:
                    self.sig_kick_done.emit(member_id, label, ok, err_msg)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._kicking_members.discard(member_id)
            for row in affected_rows:
                row.set_kick_pending(False)

    def _on_kick_done(self, member_id: str, label: str, ok: bool, err_msg: str) -> None:
        self._kicking_members.discard(member_id)
        if self._shutting_down:
            return
        if err_msg:
            self.set_status(err_msg, error=True)
        elif ok:
            self.set_status("已将「%s」移出房间" % label)
        else:
            self.set_status("观看者「%s」已离线" % label)
        self._on_poll()

    def _on_kick_all(self) -> None:
        if self.runtime is None or self._shutting_down or self._kick_all_in_flight:
            return
        reply = confirm_plain_question(
            self,
            "确认全部踢出",
            "确定要断开当前所有在线观看者的连接吗？\n共享服务将继续运行，队友可稍后手动重新连接。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        runtime = self.runtime
        self._kick_all_in_flight = True
        self._relocate_focus_if_within(self._kick_all_btn, self._client_rows)
        self._kick_all_btn.setEnabled(False)
        self.set_status("正在断开全部在线观看者…")

        def _work() -> None:
            count = 0
            err_msg = ""
            try:
                count = runtime.kick_all()
            except Exception as exc:
                err_msg = "全部踢出失败：%s" % exc
            if not self._shutting_down:
                try:
                    self.sig_kick_all_done.emit(count, err_msg)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._kick_all_in_flight = False
            self._kick_all_btn.setEnabled(bool(self._client_labels))

    def _on_kick_all_done(self, count: int, err_msg: str) -> None:
        self._kick_all_in_flight = False
        if self._shutting_down:
            return
        if err_msg:
            self.set_status(err_msg, error=True)
        elif count > 0:
            self.set_status("已断开 %d 名在线观看者的连接" % count)
        else:
            self.set_status("当前没有在线观看者")
        self._on_poll()

    def _on_manage_accounts(self) -> None:
        if self.runtime is None:
            return
        runtime = self.runtime
        dlg = AccountsDialog(
            runtime.accounts,
            parent=self,
            on_account_deleted=lambda username: runtime.drop_user_sessions(username),
        )
        dlg.exec()

    def _on_copy_logs(self) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(self._log_view.toPlainText())
            self.set_status("实时日志已复制到剪贴板")

    def _on_export_diag(self) -> None:
        if self._diag_export_in_flight or self._shutting_down:
            return
        dest = QFileDialog.getExistingDirectory(self, "选择诊断包保存目录")
        if not dest or self._shutting_down or self._diag_export_in_flight:
            return
        cfg = copy.deepcopy(self.runtime.cfg) if self.runtime is not None else None
        extra = ""
        if self.runtime is not None:
            snap = self.runtime.get_snapshot()
            extra = "在线客户端数: %d\n" % len(snap.get("clients", []))
        log_root = logs_dir()
        pid = os.getpid()

        self._diag_export_in_flight = True
        self._diag_btn.setEnabled(False)
        self.set_status("正在导出诊断包…")

        def _work() -> None:
            ok = False
            msg = ""
            fallback_text = ""
            try:
                out = build_report_zip(
                    dest,
                    config=cfg,
                    logs_dir=log_root,
                    extra_text=extra,
                    pid=pid,
                )
                ok = True
                msg = "诊断包已导出：%s" % out.name
            except Exception as exc:
                fallback_text = build_report_text(cfg, extra_text=extra)
                msg = "打包失败（已复制文本诊断）：%s" % exc
            if not self._shutting_down:
                try:
                    self.sig_diag_export_done.emit(ok, msg, fallback_text)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._diag_export_in_flight = False
            self._diag_btn.setEnabled(True)

    def _on_diag_export_done(self, ok: bool, msg: str, fallback_text: str) -> None:
        self._diag_export_in_flight = False
        self._diag_btn.setEnabled(True)
        if self._shutting_down:
            return
        if not ok and fallback_text:
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(fallback_text)
        self.set_status(msg, error=not ok)

    def _on_toggle_auto_update(self, enabled: bool) -> None:
        if self.runtime is None:
            return
        flag = bool(enabled)
        sec = ensure_cfg_section(self.runtime.cfg, "update_check")
        sec["enabled"] = flag
        if self._update_en_chk.isChecked() != flag:
            prev_loading = self._loading_forms
            self._loading_forms = True
            try:
                self._update_en_chk.setChecked(flag)
            finally:
                self._loading_forms = prev_loading
        self._submit_config_save(
            "已开启启动自动检查更新" if flag else "已关闭启动自动检查更新",
            "更新检查设置写盘失败",
            section="update_check",
        )

    def _start_manual_update_check(self, on_result: Callable[[ReleaseInfo], None] | None) -> bool:
        if self._update_check_in_flight or self._shutting_down:
            return False
        self._update_check_in_flight = True
        self._check_update_btn.setEnabled(False)

        def _work() -> None:
            info: ReleaseInfo
            try:
                info = check_release("host", current=APP_VERSION, force=True)
            except Exception as exc:
                get_logger().info("手动检查更新异常（不影响使用）：%s", exc)
                info = {"update": False, "source": "none"}
            if not self._shutting_down:
                try:
                    self.sig_manual_update_done.emit(info, on_result)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._update_check_in_flight = False
            self._check_update_btn.setEnabled(True)
            return False
        return True

    def _on_manual_update_done(self, info: object, on_result: object = None) -> None:
        self._update_check_in_flight = False
        self._check_update_btn.setEnabled(True)
        if self._shutting_down:
            return
        data: ReleaseInfo = (
            cast(ReleaseInfo, info)
            if isinstance(info, dict)
            else {"update": False, "source": "none"}
        )
        if data.get("update"):
            tag = str(data.get("tag") or data.get("version") or "").strip()
            url = str(data.get("url") or RELEASES_URL).strip()
            self._on_update_hint("有新版 %s 可下载（GitHub Releases） - %s" % (tag, url))
        elif on_result is None:
            if data.get("source") == "releases":
                self.set_status("当前已是最新版本（v%s）" % APP_VERSION)
            else:
                self.set_status("检查更新失败，请检查网络或前往 GitHub 发布页查看", error=True)
        if callable(on_result):
            on_result(data)

    def _on_open_about(self) -> None:
        auto_update = update_check_enabled(self.runtime.cfg) if self.runtime is not None else False
        dlg = AboutDialog(
            version=APP_VERSION,
            links=[("GitHub 发布页", RELEASES_URL), ("常见问题 (FAQ)", FAQ_URL)],
            parent=self,
            auto_update_enabled=auto_update,
            on_auto_update_toggled=self._on_toggle_auto_update,
            on_check_update=self._start_manual_update_check,
        )
        dlg.exec()

    def _on_update_check_toggled(self, checked: bool) -> None:
        if self._loading_forms or self.runtime is None:
            return
        self._on_toggle_auto_update(checked)

    def _on_manual_update_check(self) -> None:
        if self._start_manual_update_check(None):
            self.set_status("正在检查 GitHub Releases 新版本…")

    def _on_update_hint(self, msg: str) -> None:
        self._update_url = extract_url(msg) or ""
        head = hint_headline(msg)
        raw_ver = head.replace("有新版 ", "").split(" ")[0].strip() if head else ""
        ver = raw_ver.lstrip("vV")
        self._update_btn.setText(("新版本 v%s" % ver) if ver else "新版本")
        self._update_btn.setVisible(True)
        self.set_status(head or msg)

    # ------------------------- 服务启停/重启与系统托盘生命周期 -------------------------

    def _sync_server_controls(self, snap: dict[str, Any] | None = None) -> None:
        """同步顶栏与托盘菜单中的服务启停/重启按钮状态。"""
        if snap is not None:
            server_up = bool(snap.get("server_up", False))
            has_err = bool(snap.get("startup_error"))
        elif self.runtime is not None:
            server_up = getattr(self.runtime, "_server", None) is not None
            has_err = bool(getattr(self.runtime, "startup_error", None))
        else:
            server_up = self._server_running
            has_err = self._server_has_error

        self._server_running = server_up
        self._server_has_error = has_err
        busy = self._srv_lifecycle_in_flight

        self._srv_toggle_btn.setText("停止服务" if server_up else "启动服务")
        self._srv_toggle_btn.setToolTip(
            "停止共享监听服务并断开当前在线观看者" if server_up else "启动共享监听服务"
        )
        self._srv_toggle_btn.setEnabled(not busy)

        restart_text = "重试启动" if has_err else "重启服务"
        restart_variant = "primary" if has_err else ""
        if self._srv_restart_btn.text() != restart_text:
            self._srv_restart_btn.setText(restart_text)
        if self._srv_restart_btn.property("variant") != restart_variant:
            self._srv_restart_btn.setProperty("variant", restart_variant)
            self._srv_restart_btn.style().unpolish(self._srv_restart_btn)
            self._srv_restart_btn.style().polish(self._srv_restart_btn)
        self._srv_restart_btn.setToolTip(
            "清除启动错误并重试绑定监听端口"
            if has_err
            else "进程内重启共享服务并重载配置与编码器偏好"
        )
        self._srv_restart_btn.setEnabled(not busy)
        self._sync_tray_menu()

    def _run_server_lifecycle(self, action: str) -> None:
        if self.runtime is None or self._srv_lifecycle_in_flight or self._shutting_down:
            return
        runtime = self.runtime
        self._srv_lifecycle_in_flight = True
        self._sync_server_controls()
        pending_msg = {
            "stop": "正在停止共享服务…",
            "start": "正在启动共享服务…",
            "restart": "正在重启共享服务…",
        }.get(action, "正在更新服务状态…")
        self.set_status(pending_msg)

        def _work() -> None:
            ok = False
            msg = ""
            snap: dict[str, Any] = {}
            try:
                if action == "stop":
                    ok = runtime.stop_server(drop_clients=True, stop_frp=False)
                    msg = "共享服务已停止" if ok else "停止共享服务超时，请稍后重试"
                else:
                    ok, msg = runtime.restart_server()
                    if action == "start" and ok:
                        msg = msg.replace("服务已重启", "共享服务已启动", 1)
                snap = runtime.get_snapshot()
            except Exception as exc:
                ok = False
                msg = "服务操作失败：%s" % exc
                try:
                    snap = runtime.get_snapshot()
                except Exception:
                    snap = {}
            if not self._shutting_down:
                try:
                    self.sig_server_lifecycle_done.emit(action, ok, msg, snap)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._srv_lifecycle_in_flight = False
            self._sync_server_controls()

    def _on_toggle_server(self) -> None:
        self._run_server_lifecycle("stop" if self._server_running else "start")

    def _on_restart_server(self) -> None:
        self._run_server_lifecycle("restart")

    def _on_server_lifecycle_done(self, action: str, ok: bool, msg: str, snap_obj: object) -> None:
        self._srv_lifecycle_in_flight = False
        if self._shutting_down:
            return
        snap = snap_obj if isinstance(snap_obj, dict) else {}
        if snap:
            srv_text, srv_state = self._format_server_status(snap)
            self.set_server_status(srv_text, srv_state)
            self._sync_server_controls(snap)
        else:
            self._sync_server_controls()
        self.set_status(msg, error=not ok)
        self._on_poll()

    def _apply_pause_ui_state(self, paused: bool, *, announce: bool = True) -> None:
        """同步顶栏暂停按钮、托盘菜单勾选状态与无障碍播报。"""
        flag = bool(paused)
        changed = flag != self._local_paused
        self._local_paused = flag
        self._pause_btn.blockSignals(True)
        self._pause_btn.setChecked(flag)
        self._pause_btn.blockSignals(False)
        self._pause_btn.setProperty("variant", "danger" if flag else "")
        self._pause_btn.style().unpolish(self._pause_btn)
        self._pause_btn.style().polish(self._pause_btn)
        self._sync_tray_menu()
        if announce and changed:
            get_announcer().announce(
                self._pause_btn,
                "已暂停本机画面共享" if flag else "已恢复本机画面共享",
                urgency="polite",
            )

    def _on_toggle_pause(self, checked: bool | None = None) -> None:
        """切换房主本机画面采集与推流暂停状态，不断开房间或队友中继。"""
        target = (not self._local_paused) if checked is None else bool(checked)
        set_paused_fn = getattr(self.runtime, "set_local_paused", None)
        if callable(set_paused_fn):
            actual = bool(set_paused_fn(target))
        else:
            actual = target
        self._apply_pause_ui_state(actual, announce=True)
        if actual:
            self.set_perf_text("已暂停共享", "busy")
            self.set_status("已暂停本机画面共享（房间与队友连接保持在线）")
        else:
            self.set_perf_text("恢复中…", "neutral")
            self.set_status("已恢复本机画面共享")

    def is_tray_available(self) -> bool:
        """返回共享端系统托盘图标是否已创建且系统托盘可用。"""
        return self._tray is not None and QSystemTrayIcon.isSystemTrayAvailable()

    def set_hide_to_tray(self, enabled: bool) -> None:
        """设置关闭窗口时是否拦截并隐藏至系统托盘。"""
        self._hide_to_tray_enabled = bool(enabled)
        self._tray_pill.setVisible(self._hide_to_tray_enabled and self.is_tray_available())

    def allow_close(self) -> None:
        """放行窗口直接关闭（用于托盘菜单「退出」或应用关停）。"""
        self._force_close = True

    def _active_viewer_count(self) -> int:
        if self.runtime is not None:
            lock = getattr(self.runtime, "clients_lock", None)
            clients = getattr(self.runtime, "clients", None)
            if lock is not None and clients is not None:
                with lock:
                    return len(clients)
            if isinstance(clients, dict):
                return len(clients)
        return len(self._client_labels)

    def _confirm_quit_with_viewers(self) -> bool:
        """若有观看者在线，弹窗确认后才允许真正退出或关闭服务。"""
        count = self._active_viewer_count()
        if count <= 0:
            return True
        reply = confirm_plain_question(
            self,
            "确认退出共享端",
            "当前仍有 %d 名观看者在线，退出将立即停止共享服务并断开所有连接。\n确定要退出吗？"
            % count,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _setup_tray(self, icon: QIcon) -> None:
        """在系统托盘可用时创建共享端托盘图标与右键菜单，支持后台常驻、服务启停与快捷暂停。"""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.set_hide_to_tray(False)
            return

        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("%s 共享端" % APP_NAME)
        menu = QMenu()
        menu.aboutToShow.connect(self._sync_tray_menu)

        act_toggle = menu.addAction("隐藏共享控制台")
        act_toggle.triggered.connect(self.toggle_console)

        act_pause = menu.addAction("暂停画面共享")
        act_pause.setCheckable(True)
        act_pause.setChecked(self._local_paused)
        act_pause.triggered.connect(self._on_toggle_pause)

        menu.addSeparator()

        act_toggle_srv = menu.addAction("停止服务")
        act_toggle_srv.triggered.connect(self._on_toggle_server)

        act_restart_srv = menu.addAction("重启服务")
        act_restart_srv.triggered.connect(self._on_restart_server)

        menu.addSeparator()

        act_quit = menu.addAction("退出 %s 共享端" % APP_NAME)
        act_quit.triggered.connect(self.quit_app)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)

        self._tray = tray
        self._tray_menu = menu
        self._act_toggle_window = act_toggle
        self._act_toggle_pause = act_pause
        self._act_toggle_server = act_toggle_srv
        self._act_restart_server = act_restart_srv
        self._act_quit = act_quit
        self.set_hide_to_tray(True)
        self._sync_tray_menu()

    def show_tray_icon(self) -> None:
        """显示共享端系统托盘图标（仅在托盘可用时生效）。"""
        if self.is_tray_available():
            assert self._tray is not None
            self._tray.show()

    def _sync_tray_menu(self) -> None:
        self._tray_pill.setVisible(self._hide_to_tray_enabled and self.is_tray_available())
        if self._act_toggle_window is not None:
            shown = self.isVisible() and not self.isMinimized()
            self._act_toggle_window.setText("隐藏共享控制台" if shown else "显示共享控制台")
        if self._act_toggle_pause is not None:
            self._act_toggle_pause.blockSignals(True)
            self._act_toggle_pause.setChecked(self._local_paused)
            self._act_toggle_pause.blockSignals(False)
        if self._act_toggle_server is not None:
            self._act_toggle_server.setText("停止服务" if self._server_running else "启动服务")
            self._act_toggle_server.setEnabled(not self._srv_lifecycle_in_flight)
        if self._act_restart_server is not None:
            self._act_restart_server.setText("重试启动" if self._server_has_error else "重启服务")
            self._act_restart_server.setEnabled(not self._srv_lifecycle_in_flight)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_console()

    def show_console(self) -> None:
        """恢复并激活共享端控制台窗口（兼容隐藏与最小化状态）。"""
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
        self._sync_tray_menu()

    def toggle_console(self) -> None:
        """在显示与隐藏到托盘之间切换共享端控制台窗口。"""
        if self.isVisible() and not self.isMinimized():
            if self.is_tray_available():
                self._notify_hidden_to_tray()
                self.hide()
                self.sig_hidden_to_tray.emit()
            else:
                self.showMinimized()
            self._sync_tray_menu()
        else:
            self.show_console()

    def _notify_hidden_to_tray(self) -> None:
        """隐藏至系统托盘前播报无障碍状态，并仅在首次隐藏时弹出一次性气泡提示。"""
        if not self.is_tray_available():
            return
        msg = "共享端已隐藏到系统托盘，房间与队友连接仍在后台运行；点击托盘图标可重新打开控制台。"
        get_announcer().announce(self._status_lbl, msg, urgency="assertive", force=True)
        if self._tray_notice_shown:
            return
        assert self._tray is not None
        self._tray_notice_shown = True
        self._tray.showMessage(
            "%s 共享端" % APP_NAME,
            msg,
            QSystemTrayIcon.MessageIcon.Information,
            4000,
        )

    def quit_app(self) -> None:
        """显式退出共享端：存在在线观看者时先确认，再放行窗口关闭、隐藏托盘并退出事件循环。"""
        if self._quitting:
            return
        if not self._confirm_quit_with_viewers():
            return
        self._quitting = True
        self.allow_close()
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._hide_to_tray_enabled and not self._force_close and self.is_tray_available():
            event.ignore()
            self._notify_hidden_to_tray()
            self.hide()
            self._sync_tray_menu()
            self.sig_hidden_to_tray.emit()
            return
        if not self._force_close and not self._quitting:
            if not self._confirm_quit_with_viewers():
                event.ignore()
                return
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
        self._shutting_down = True
        self._poll_timer.stop()
        if self._log_handler is not None:
            get_logger().removeHandler(self._log_handler)
            self._log_handler = None
        self._config_executor.shutdown(wait=True, cancel_futures=False)
        self._worker_pool.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)


def run_host_gui(runtime: HostRuntime, splash: SplashWindow | None = None) -> int:
    """启动共享端 Qt 主循环；系统托盘可用时关闭窗口最小化到托盘，显式退出时关闭服务与 frpc。"""
    app = ensure_qt_app()
    win = HostConsoleWindow(runtime, enable_tray=True)
    tray_active = win.is_tray_available()
    app.setQuitOnLastWindowClosed(not tray_active)
    if tray_active:
        win.show_tray_icon()

    def _on_about_to_quit() -> None:
        win.allow_close()
        if win._tray is not None:
            try:
                win._tray.hide()
            except Exception:
                pass
        if not win._shutting_down:
            win.close()
        runtime.shutdown()

    app.aboutToQuit.connect(_on_about_to_quit)
    win.show()
    win._sync_tray_menu()
    if splash is not None:
        splash.finish()

    def _post_update(msg: str) -> None:
        QTimer.singleShot(0, lambda: win._on_update_hint(msg))

    start_background_check(runtime.cfg, post_msg=_post_update, role="host")
    return int(app.exec())
