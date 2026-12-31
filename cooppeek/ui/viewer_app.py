# -*- coding: utf-8 -*-
"""观看端事件驱动 PySide6 应用壳：将网络/解码事件经队列信号零轮询投递至主线程。"""

from __future__ import annotations

import concurrent.futures
import copy
import os
import queue
import sys
import threading
from collections.abc import Callable
from typing import Any, cast

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMenu,
    QMessageBox,
    QStyle,
    QSystemTrayIcon,
)

from cooppeek.core.constants import APP_NAME, APP_VERSION
from cooppeek.core.diag import build_report_text, build_report_zip
from cooppeek.core.logging import get_logger
from cooppeek.core.paths import find_bundled_asset, logs_dir
from cooppeek.core.update import (
    FAQ_URL,
    RELEASES_URL,
    ReleaseInfo,
    check_release,
    extract_url,
    hint_headline,
    open_url,
    start_background_check,
)
from cooppeek.ui.dialogs import (
    AboutDialog,
    CertConfirmDialog,
    LoginDialog,
    QuickJoinDialog,
    ShareInviteToast,
    SharePickerDialog,
    ShareSelection,
)
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.share_controller import AsyncShareController, ShareInviteManager
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.stage_window import StageWindow
from cooppeek.ui.theme import apply_theme
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import channel_status_label, confirm_plain_question, get_announcer
from cooppeek.viewer.channel import Channel, ChannelSnapshot
from cooppeek.viewer.controller import ViewerController, compute_panel_geometry
from cooppeek.viewer.hotkeys import HOTKEY_ACTION_LABELS, HotkeyManager


def ensure_qt_app(argv: list[str] | None = None) -> QApplication:
    """获取或创建进程唯一 QApplication，应用 v3 主题并加载应用图标。"""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(argv if argv is not None else sys.argv)
    apply_theme(app)
    icon = load_app_icon(app)
    if not icon.isNull():
        app.setWindowIcon(icon)
    return app


def find_app_icon() -> str | None:
    """按 _MEIPASS -> exe_dir -> 仓库根顺序查找 assets/app.ico。"""
    return find_bundled_asset("app.ico")


def load_app_icon(app: QApplication | None = None) -> QIcon:
    """加载 assets/app.ico；缺失或不可读时回退到 Qt 标准图标。"""
    icon_path = find_app_icon()
    if icon_path:
        icon = QIcon(icon_path)
        if not icon.isNull():
            return icon
    inst = app if app is not None else QApplication.instance()
    if isinstance(inst, QApplication):
        return inst.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
    return QIcon()


class ViewerApp(QObject):
    """观看端主装配壳：协调控制器、悬浮窗、三栏控制台与全局热键。"""

    sig_ui_wake = Signal()
    sig_frame = Signal(object)
    sig_status = Signal(object)
    sig_room = Signal(object)
    sig_update_msg = Signal(str)
    sig_source_switched = Signal(object, int, str, bool, str, str)
    sig_member_share_result = Signal(object, bool, str)
    sig_share_health_result = Signal(object)
    sig_remove_channel_result = Signal(object, str)
    sig_persist_channels_error = Signal(str)
    sig_diag_export_done = Signal(bool, str, str)
    sig_manual_update_done = Signal(object, object)

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        addr_override: str | None = None,
        auto_start_channels: bool = True,
        enable_hotkeys: bool = True,
    ) -> None:
        super().__init__(None)
        self.controller = ViewerController(
            cfg,
            addr_override=addr_override,
            auto_start_channels=auto_start_channels,
        )
        self._enable_hotkeys = enable_hotkeys
        self._last_drawn_serial: tuple[int, int] = (-1, -1)
        self._update_url = ""
        self._cred_modal_open = False
        self._cert_modal_open = False
        self.controller.has_cert_confirm_ui = True
        self._shutting_down = False
        self._quitting = False
        self._diag_export_in_flight = False
        self._update_check_in_flight = False
        self._stage_geometry_restored = False
        self._overlay_suppressed_by_stage = False
        self._tray_notice_shown = False
        self._last_share_window_status = ""
        self._hotkey_capturing = False
        self._tray: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._act_toggle_panel: QAction | None = None
        self._act_overlay_visible: QAction | None = None
        self._act_click_through: QAction | None = None
        self._act_reset_overlay: QAction | None = None
        self._act_quit: QAction | None = None
        self._io_lock = threading.Lock()
        self._in_flight_actions: set[Any] = set()
        self._source_gen: dict[int, int] = {}
        self._pending_source_reqs: dict[int, tuple[str, Any, str, int]] = {}
        self._source_switch_in_flight: set[int] = set()
        self._pending_persist_count = 0
        self._persist_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cooppeek-viewer-cfg",
        )
        self._worker_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="cooppeek-viewer-ui",
        )

        # 主界面组件
        self.overlay = OverlayWindow(
            title="等待连接频道…",
            on_toggle_panel=self.toggle_panel,
            on_next_source=lambda: self._step_source(1),
            on_toggle_click_through=self._toggle_click_through,
            on_position_changed=self._on_overlay_position_changed,
            on_width_resized=self._on_overlay_width_resized,
            on_toggle_visible=self._toggle_overlay_visible,
            on_toggle_mute=self._toggle_audio_muted,
            on_open_stage=self.open_stage_window,
            on_toggle_stage_fullscreen=self.toggle_stage_fullscreen,
        )
        self.stage = StageWindow(
            title="等待连接频道…",
            on_next_source=lambda: self._step_source(1),
            on_fullscreen_changed=self._on_stage_fullscreen_changed,
            on_geometry_changed=self._on_stage_geometry_changed,
            on_closed=self._on_stage_closed,
        )
        self.panel = ViewerPanelWindow()
        self._share_controller = AsyncShareController(self._worker_pool, parent=self)
        self._invite_manager = ShareInviteManager(
            self.panel,
            on_accept=self._on_invite_accepted,
            on_decline=self._on_invite_declined,
            parent=self,
        )

        # 绑定跨线程事件驱动钩子（全部通过 QueuedConnection 回到 Qt 主线程）
        self.sig_ui_wake.connect(self._on_ui_wake, Qt.ConnectionType.QueuedConnection)
        self.sig_frame.connect(self._on_frame_signal, Qt.ConnectionType.QueuedConnection)
        self.sig_status.connect(self._on_status_signal, Qt.ConnectionType.QueuedConnection)
        self.sig_room.connect(self._on_room_signal, Qt.ConnectionType.QueuedConnection)
        self.sig_update_msg.connect(self._on_update_msg, Qt.ConnectionType.QueuedConnection)
        self.sig_source_switched.connect(
            self._on_source_switched, Qt.ConnectionType.QueuedConnection
        )
        self._share_controller.sig_result.connect(
            self._on_share_result, Qt.ConnectionType.QueuedConnection
        )
        self.sig_member_share_result.connect(
            self._on_member_share_result, Qt.ConnectionType.QueuedConnection
        )
        self.sig_share_health_result.connect(
            self._on_share_health_result, Qt.ConnectionType.QueuedConnection
        )
        self.sig_remove_channel_result.connect(
            self._on_remove_channel_result, Qt.ConnectionType.QueuedConnection
        )
        self.sig_persist_channels_error.connect(
            self._on_persist_channels_error, Qt.ConnectionType.QueuedConnection
        )
        self.sig_diag_export_done.connect(
            self._on_diag_export_done, Qt.ConnectionType.QueuedConnection
        )
        self.sig_manual_update_done.connect(
            self._on_manual_update_done, Qt.ConnectionType.QueuedConnection
        )

        self.controller.on_ui_wake = self.sig_ui_wake.emit
        self.controller.on_frame_hook = lambda ch: self.sig_frame.emit(ch)
        self.controller.on_status_hook = lambda ch: self.sig_status.emit(ch)
        self.controller.on_room_hook = lambda ch: self.sig_room.emit(ch)
        self.controller.on_panel_status_hook = self._show_panel_status
        self.controller.on_share_invite_hook = self._show_share_invite

        # 绑定控制台交互信号
        self.panel.sig_select_channel.connect(self._on_select_channel)
        self.panel.sig_add_channel.connect(self._on_add_channel)
        self.panel.sig_remove_channel.connect(self._on_remove_channel)
        self.panel.sig_select_source.connect(self._on_select_source)
        self.panel.sig_next_source.connect(lambda: self._step_source(1))
        self.panel.sig_request_member_share.connect(self._on_request_member_share)
        self.panel.sig_toggle_share.connect(self._on_toggle_share)
        self.panel.sig_switch_share_source.connect(self._on_switch_share_source)
        self.panel.sig_width_changed.connect(self._on_width_changed)
        self.panel.sig_alpha_changed.connect(self._on_alpha_changed)
        self.panel.sig_audio_muted_toggled.connect(self._on_audio_muted_changed)
        self.panel.sig_audio_volume_changed.connect(self._on_audio_volume_changed)
        self.panel.sig_preset_clicked.connect(self._on_preset_clicked)
        self.panel.sig_click_through_toggled.connect(self._on_click_through_changed)
        self.panel.sig_overlay_visible_toggled.connect(self._on_overlay_visible_changed)
        self.panel.sig_open_stage.connect(self.open_stage_window)
        self.panel.sig_toggle_stage_fullscreen.connect(self.toggle_stage_fullscreen)
        self.panel.sig_panel_topmost_toggled.connect(self._on_panel_topmost_changed)
        self.panel.sig_toggle_panel.connect(self.toggle_panel)
        self.panel.sig_snap_overlay_corner.connect(self._on_snap_overlay_corner)
        self.panel.sig_nudge_overlay_pos.connect(self._on_nudge_overlay_pos)
        self.panel.sig_reset_overlay_pos.connect(self._on_reset_overlay_pos)
        self.panel.sig_hotkey_changed.connect(self._on_hotkey_changed)
        self.panel.sig_hotkey_capture_changed.connect(self._on_hotkey_capture_changed)
        self.panel.sig_hotkeys_reset.connect(self._on_hotkeys_reset)
        self.panel.sig_open_about.connect(self._on_open_about)
        self.panel.sig_copy_diag.connect(self._on_copy_diag)
        self.panel.sig_export_diag.connect(self._on_export_diag)
        self.panel.sig_open_logs_dir.connect(self._on_open_logs_dir)
        self.panel.sig_open_update.connect(self._on_open_update)
        self.panel.sig_retry_auth.connect(self._on_retry_auth)
        self.panel.sig_reconnect_channel.connect(self._on_reconnect_channel)
        self.panel.sig_switch_account.connect(self._on_switch_account)
        self.panel.sig_reconnect.connect(self._on_reconnect)
        self.panel.sig_reverify_tls.connect(self._on_reverify_tls)
        self.panel.sig_update_tls_pin.connect(self._on_update_tls_pin)
        self.panel.sig_hidden_to_tray.connect(self._on_panel_hidden_to_tray)
        self.panel.sig_closing.connect(self._on_panel_closing)

        # 低频遥测定时器（仅用于刷新 FPS/延迟/共享健康，非画面轮询）
        self._last_playback_announce_key: tuple[int, str, str, str, bool] | None = None
        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.setInterval(500)
        self._telemetry_timer.timeout.connect(self._on_telemetry_tick)

        self._hotkeys: HotkeyManager | None = None
        if self._enable_hotkeys:
            self._hotkeys = HotkeyManager(
                dispatch=self._post_hotkey,
                on_ready=self._on_hotkeys_ready,
                bindings=self.controller.hotkey_bindings,
            )

        app_icon = load_app_icon()
        if not app_icon.isNull():
            self.panel.setWindowIcon(app_icon)
            self.stage.setWindowIcon(app_icon)
        self._setup_tray(app_icon)
        self._apply_initial_appearance()

    def _post_hotkey(self, act: str) -> None:
        self.controller.post_ui(lambda: self._dispatch_hotkey(act))

    # ------------------------- 初始化与运行 -------------------------

    def _apply_initial_appearance(self) -> None:
        self.overlay.set_display_width(self.controller.display_width)
        self.overlay.set_alpha(self.controller.alpha)
        self.overlay.set_click_through(self.controller.click_through)
        self.overlay.set_audio_muted(self.controller.audio_muted)

        self.panel.set_width_value(self.controller.display_width)
        self.panel.set_alpha_value(self.controller.alpha)
        self.panel.set_audio_muted_value(self.controller.audio_muted)
        self.panel.set_audio_volume_value(self.controller.audio_volume)
        self.panel.set_click_through_value(self.controller.click_through)
        self.panel.set_overlay_visible_value(self.controller.overlay_visible)
        self.panel.set_panel_topmost_value(self.controller.panel_topmost)
        self.panel.set_hotkey_bindings(self.controller.effective_hotkey_bindings())
        self._apply_panel_topmost(self.controller.panel_topmost)
        self._sync_tray_menu()

    # ------------------------- 系统托盘与恢复入口 -------------------------

    def _is_tray_available(self) -> bool:
        return self._tray is not None and QSystemTrayIcon.isSystemTrayAvailable()

    def _setup_tray(self, icon: QIcon) -> None:
        """在系统托盘可用时创建托盘图标与右键菜单，避免隐藏面板或热键冲突后无法找回窗口。"""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.panel.set_hide_to_tray(False)
            return

        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip(APP_NAME)
        menu = QMenu()
        menu.aboutToShow.connect(self._sync_tray_menu)

        act_toggle = menu.addAction("隐藏控制面板")
        act_toggle.triggered.connect(self.toggle_panel)

        act_ov = menu.addAction("显示悬浮窗")
        act_ov.setCheckable(True)
        act_ov.setChecked(self.controller.overlay_visible)
        act_ov.triggered.connect(self._on_tray_overlay_visible)

        act_ct = menu.addAction("悬浮窗鼠标穿透")
        act_ct.setCheckable(True)
        act_ct.setChecked(self.controller.click_through)
        act_ct.triggered.connect(self._on_tray_click_through)

        act_reset = menu.addAction("重置悬浮窗位置")
        act_reset.triggered.connect(self._on_reset_overlay_pos)

        menu.addSeparator()

        act_quit = menu.addAction("退出 CoopPeek")
        act_quit.triggered.connect(self.quit_app)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)

        self._tray = tray
        self._tray_menu = menu
        self._act_toggle_panel = act_toggle
        self._act_overlay_visible = act_ov
        self._act_click_through = act_ct
        self._act_reset_overlay = act_reset
        self._act_quit = act_quit
        self.panel.set_hide_to_tray(True)

    def _sync_tray_menu(self) -> None:
        if self._act_toggle_panel is not None:
            panel_shown = self.panel.isVisible() and not self.panel.isMinimized()
            self._act_toggle_panel.setText("隐藏控制面板" if panel_shown else "显示控制面板")
        if self._act_overlay_visible is not None:
            self._act_overlay_visible.setChecked(bool(self.controller.overlay_visible))
        if self._act_click_through is not None:
            self._act_click_through.setChecked(bool(self.controller.click_through))

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_panel()

    def _on_tray_click_through(self, checked: bool) -> None:
        self.panel.set_click_through_value(checked)
        self._on_click_through_changed(checked)

    def _on_tray_overlay_visible(self, checked: bool) -> None:
        self.panel.set_overlay_visible_value(checked)
        self._on_overlay_visible_changed(checked)

    def _notify_hidden_to_tray(self) -> None:
        """首次隐藏至托盘时弹出一次性气泡提示，说明如何重新打开控制面板。"""
        if self._tray_notice_shown or not self._is_tray_available():
            return
        assert self._tray is not None
        self._tray_notice_shown = True
        panel_key = (
            self.controller.effective_hotkey_bindings().get("toggle_panel", "Ctrl+Alt+P")
            or "未绑定"
        )
        self._tray.showMessage(
            APP_NAME,
            "控制面板已隐藏到系统托盘，点击托盘图标或按 %s 可重新打开。" % panel_key,
            QSystemTrayIcon.MessageIcon.Information,
            4000,
        )

    def _on_panel_hidden_to_tray(self) -> None:
        self._notify_hidden_to_tray()
        self._sync_tray_menu()

    def _on_panel_closing(self) -> None:
        self.quit_app()

    def quit_app(self) -> None:
        """干净退出 CoopPeek：放行控制面板关闭、隐藏托盘、关闭悬浮窗与独立舞台并退出事件循环。"""
        if self._quitting:
            return
        self._quitting = True
        self.panel.allow_close()
        self.stage.allow_close()
        self.shutdown()
        self.stage.close()
        self.overlay.close()
        self.panel.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _apply_panel_topmost(self, enabled: bool) -> None:
        was_visible = self.panel.isVisible()
        pos = self.panel.pos()
        self.panel.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(enabled))
        if was_visible:
            self.panel.show()
            self.panel.move(pos)

    def _restore_or_position_overlay(self) -> None:
        saved_pos = self.controller.overlay_pos
        if saved_pos is not None:
            self.overlay.restore_position(saved_pos[0], saved_pos[1])
        else:
            self.overlay.position_top_right()

    def _sync_overlay_visibility(self) -> None:
        """仅在存在活跃频道且用户未隐藏悬浮窗、且未被同屏全屏舞台抑制时显示悬浮窗。"""
        if self._shutting_down or self._quitting:
            return
        should_show = (
            self.controller.active_channel is not None
            and self.controller.overlay_visible
            and not self._overlay_suppressed_by_stage
        )
        if should_show:
            if not self.overlay.isVisible():
                self.overlay.show()
                if not self.overlay._user_moved:
                    self._restore_or_position_overlay()
        else:
            if self.overlay.isVisible():
                self.overlay.hide()

    # ------------------------- 独立舞台窗口与全屏协同 -------------------------

    def _ensure_stage_geometry_restored(self) -> None:
        if self._stage_geometry_restored:
            return
        self._stage_geometry_restored = True
        saved = self.controller.stage_geometry
        if saved is not None:
            self.stage.restore_geometry_clamped(saved)

    def _sync_stage_content(self) -> None:
        self._refresh_channels_and_overlay_text()
        active = self.controller.active_channel
        if active is not None:
            self._render_active_frame(active)

    def open_stage_window(self) -> None:
        """打开可自由缩放的独立舞台窗口（恢复上次多屏钳制几何）。"""
        self._ensure_stage_geometry_restored()
        if self.stage.is_fullscreen():
            self.stage.exit_fullscreen()
        if self.stage.isMinimized():
            self.stage.showNormal()
        else:
            self.stage.show()
        self.stage.raise_()
        self.stage.activateWindow()
        self._sync_stage_content()

    def open_stage_fullscreen(self) -> None:
        """在独立舞台窗口中进入原生全屏。"""
        self._ensure_stage_geometry_restored()
        self.stage.enter_fullscreen()
        self._sync_stage_content()

    def toggle_stage_fullscreen(self) -> None:
        """切换独立舞台原生全屏：未打开或窗口态时进入全屏，已全屏时退出并恢复几何。"""
        if self.stage.isVisible() and self.stage.is_fullscreen():
            self.stage.exit_fullscreen()
        else:
            self.open_stage_fullscreen()

    def _is_overlay_on_stage_screen(self) -> bool:
        stage_screen = self.stage.screen() or QGuiApplication.screenAt(
            self.stage.geometry().center()
        )
        overlay_screen = self.overlay.screen() or QGuiApplication.screenAt(
            self.overlay.geometry().center()
        )
        if stage_screen is None or overlay_screen is None:
            return True
        return (
            stage_screen is overlay_screen or stage_screen.geometry() == overlay_screen.geometry()
        )

    def _on_stage_fullscreen_changed(self, is_fullscreen: bool) -> None:
        if is_fullscreen:
            if self.overlay.isVisible() and self._is_overlay_on_stage_screen():
                self._overlay_suppressed_by_stage = True
                self.overlay.hide()
        else:
            if self._overlay_suppressed_by_stage:
                self._overlay_suppressed_by_stage = False
                self._sync_overlay_visibility()

    def _on_stage_geometry_changed(self, x: int, y: int, w: int, h: int) -> None:
        if not self._shutting_down:
            self.controller.set_stage_geometry((x, y, w, h))

    def _on_stage_closed(self) -> None:
        if self._overlay_suppressed_by_stage:
            self._overlay_suppressed_by_stage = False
            self._sync_overlay_visibility()

    def _position_windows(self) -> None:
        overlay_visible = self.overlay.isVisible()
        if overlay_visible:
            self._restore_or_position_overlay()
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        screen_rect = (geo.left(), geo.top(), geo.width(), geo.height())
        ov_rect = self.overlay.float_rect() if overlay_visible else None
        x, y, w, h = compute_panel_geometry(
            screen_rect,
            ov_rect,
            (self.panel.width(), self.panel.height()),
            min_panel_w=self.panel.minimumWidth(),
            min_panel_h=self.panel.minimumHeight(),
        )
        self.panel.resize(w, h)
        self.panel.move(x, y)

    def run(self, splash: SplashWindow | None = None) -> int:
        app = ensure_qt_app()
        app.aboutToQuit.connect(self.shutdown)
        if self._is_tray_available():
            assert self._tray is not None
            app.setQuitOnLastWindowClosed(False)
            self._tray.show()

        self._refresh_all_views()
        self._sync_overlay_visibility()
        self.panel.show()
        self._position_windows()
        self._sync_tray_menu()
        if splash is not None:
            splash.finish()

        self.controller.mainloop_ready.set()
        self._telemetry_timer.start()
        if self._hotkeys is not None:
            self._hotkeys.start()
        start_background_check(
            self.controller.cfg,
            post_msg=lambda msg: self.sig_update_msg.emit(msg),
            role="viewer",
        )
        return int(app.exec())

    def shutdown(self) -> None:
        self.panel.allow_close()
        self.stage.allow_close()
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
        if self._shutting_down:
            return
        self._shutting_down = True
        stage_geom = self.stage.windowed_geometry()
        if stage_geom is not None:
            self.controller.set_stage_geometry(stage_geom)
        self.stage.close()
        self._telemetry_timer.stop()
        if self._hotkeys is not None:
            self._hotkeys.stop()
        self._share_controller.shutdown()
        self._invite_manager.clear()
        self._persist_executor.shutdown(wait=True, cancel_futures=False)
        self.controller.shutdown()
        self._worker_pool.shutdown(wait=False, cancel_futures=True)

    @property
    def _invite_toasts(self) -> list[ShareInviteToast]:
        """兼容外部与测试访问当前可见的悬浮邀请条列表。"""
        return self._invite_manager.visible_toasts()

    # ------------------------- 后台工作池调度辅助 -------------------------

    def _submit_io(self, fn: Callable[[], None]) -> bool:
        if self._shutting_down:
            return False
        try:
            self._worker_pool.submit(fn)
            return True
        except RuntimeError:
            return False

    def _safe_emit(self, signal: Any, *args: Any) -> None:
        if self._shutting_down:
            return
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _dispatch_share_health(self, channels: list[Channel]) -> None:
        if not channels:
            return
        with self._io_lock:
            if "share_health" in self._in_flight_actions:
                return
            self._in_flight_actions.add("share_health")

        def _work() -> None:
            crashes: list[tuple[Channel, str]] = []
            active_status = ""
            active_ch = self.controller.active_channel
            for ch in channels:
                err: str | None = None
                try:
                    err = ch.check_share_health()
                except Exception as exc:
                    err = str(exc)
                if isinstance(err, str) and err:
                    crashes.append((ch, err))
                elif ch is active_ch and hasattr(ch, "share_status_message"):
                    try:
                        msg = ch.share_status_message()
                        if isinstance(msg, str) and msg:
                            active_status = msg
                    except Exception:
                        pass
            self._safe_emit(self.sig_share_health_result, (crashes, active_status))

        if not self._submit_io(_work):
            with self._io_lock:
                self._in_flight_actions.discard("share_health")

    def _on_share_health_result(self, payload: object) -> None:
        with self._io_lock:
            self._in_flight_actions.discard("share_health")
        if self._shutting_down:
            return
        active_status = ""
        crashes_obj: object = payload
        if isinstance(payload, tuple) and len(payload) == 2:
            crashes_obj, raw_status = payload
            if isinstance(raw_status, str):
                active_status = raw_status
        if not isinstance(crashes_obj, list):
            return
        active = self.controller.active_channel
        had_active_crash = False
        for item in crashes_obj:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            ch_obj, err_obj = item
            if not isinstance(err_obj, str) or not err_obj:
                continue
            if active is ch_obj:
                had_active_crash = True
                self._last_share_window_status = ""
                self.panel.set_share_state(False, pending=False)
                if "窗口已关闭" in err_obj or "窗口句柄无效" in err_obj:
                    self.panel.set_share_warning(err_obj, severity="error")
                    self.panel.set_status(
                        "本机屏幕共享已停止：%s（可点击「共享我的屏幕」重新选择源）" % err_obj,
                        error=True,
                    )
                else:
                    self.panel.set_share_warning("")
                    self.panel.set_status("本机屏幕共享已停止：%s" % err_obj, error=True)
            else:
                ch_name = str(getattr(ch_obj, "name", "") or "后台频道")
                self.panel.set_status(
                    "频道「%s」屏幕共享已停止：%s" % (ch_name, err_obj), error=True
                )
        if not had_active_crash and active_status != self._last_share_window_status:
            prev_status = self._last_share_window_status
            self._last_share_window_status = active_status
            if active_status:
                self.panel.set_share_warning(active_status, severity="warn")
                self.panel.set_status(active_status)
            else:
                self.panel.set_share_warning("")
                if (
                    prev_status
                    and active is not None
                    and active.share_enabled
                    and active.share_alive
                ):
                    self.panel.set_status("共享窗口已恢复，画面继续上传")

    def _enqueue_source_request(
        self,
        ch: Channel,
        kind: str,
        payload: Any,
        prefix: str,
    ) -> None:
        ch_id = id(ch)
        should_start = False
        with self._io_lock:
            gen = self._source_gen.get(ch_id, 0) + 1
            self._source_gen[ch_id] = gen
            prev = self._pending_source_reqs.get(ch_id)
            if kind == "step" and prev is not None and prev[0] == "step":
                # 合并连续快捷键切源偏移，避免队列堆积多次阻塞发送。
                self._pending_source_reqs[ch_id] = (
                    "step",
                    int(prev[1]) + int(payload),
                    prefix,
                    gen,
                )
            else:
                self._pending_source_reqs[ch_id] = (kind, payload, prefix, gen)
            if ch_id not in self._source_switch_in_flight:
                self._source_switch_in_flight.add(ch_id)
                should_start = True

        if should_start and not self._submit_io(lambda: self._run_source_switch_worker(ch)):
            with self._io_lock:
                self._source_switch_in_flight.discard(ch_id)
                self._pending_source_reqs.pop(ch_id, None)

    def _run_source_switch_worker(self, ch: Channel) -> None:
        ch_id = id(ch)
        while True:
            with self._io_lock:
                req = self._pending_source_reqs.pop(ch_id, None)
                if req is None:
                    self._source_switch_in_flight.discard(ch_id)
                    return
            if self._shutting_down:
                with self._io_lock:
                    self._pending_source_reqs.pop(ch_id, None)
                    self._source_switch_in_flight.discard(ch_id)
                return

            kind, payload, prefix, gen = req
            target = ""
            ok = False
            err_msg = ""
            skip_emit = False
            try:
                if kind == "select":
                    target = str(payload)
                    ok = bool(ch.switch_source(target))
                else:
                    if self.controller.active_channel is not ch:
                        skip_emit = True
                    else:
                        stepped = self.controller.step_source(int(payload))
                        if stepped is None:
                            skip_emit = True
                        else:
                            target = stepped
                            ok = True
            except Exception as exc:
                ok = False
                err_msg = "切换画面源失败：%s" % exc

            with self._io_lock:
                has_newer = ch_id in self._pending_source_reqs
            if has_newer or skip_emit:
                continue
            self._safe_emit(self.sig_source_switched, ch, gen, target, ok, prefix, err_msg)

    def _on_source_switched(
        self,
        ch_obj: object,
        gen: int,
        target: str,
        ok: bool,
        prefix: str,
        err_msg: str,
    ) -> None:
        if self._shutting_down or self.controller.active_channel is not ch_obj:
            return
        with self._io_lock:
            latest_gen = self._source_gen.get(id(ch_obj), 0)
        if gen != latest_gen:
            return
        ch = self.controller.active_channel
        if ch is None:
            return
        if err_msg:
            self._refresh_room(ch)
            self.panel.set_status(err_msg, error=True)
            return
        if not ok:
            self._refresh_room(ch)
            self.panel.set_status("切换画面源失败（网络繁忙或已断开）", error=True)
            return
        self._last_drawn_serial = (-1, -1)
        self._refresh_room(ch)
        src_label = self._resolve_source_name(ch, target, host_label="房主画面")
        self.panel.set_status("%s%s" % (prefix, src_label))

    def _sync_active_share_state(self) -> None:
        """按当前活跃频道的在途请求或实际快照同步共享按钮状态。"""
        active = self.controller.active_channel
        if active is None:
            self.panel.set_share_state(False, pending=False)
            return
        pending_target = self._share_controller.pending_target(active)
        if pending_target is not None:
            self.panel.set_share_state(
                pending_target,
                pending=True,
                switching=self._share_controller.pending_switching(active),
            )
        else:
            snap = active.snapshot()
            self.panel.set_share_state(
                snap.sharing,
                pending=False,
                source_label=snap.share_source_label,
                quality_label=snap.share_quality_label,
                demand_active=snap.share_demand_active,
                connected=(snap.status == "receiving"),
            )

    def _open_share_picker(self, *, title_suffix: str = "") -> ShareSelection | None:
        """弹出统一共享源选择器；用户取消时返回 None，绝不提前上传任何画面。"""
        dlg = SharePickerDialog(
            initial_settings=self.controller.share_settings,
            title_suffix=title_suffix,
            parent=self.panel if self.panel.isVisible() else None,
        )
        if dlg.exec() == SharePickerDialog.DialogCode.Accepted and dlg.result_selection is not None:
            return dlg.result_selection
        return None

    def _dispatch_set_share(
        self,
        ch: Channel,
        enabled: bool,
        *,
        requester: str = "",
        share_config: dict[str, Any] | None = None,
    ) -> None:
        req_id = self._share_controller.request_share(
            ch,
            enabled,
            requester=requester,
            share_config=share_config,
        )
        if req_id is None:
            return
        with self._io_lock:
            self._in_flight_actions.add("share_toggle")
        if self.controller.active_channel is ch:
            self.panel.set_share_state(enabled, pending=True)

    def _dispatch_switch_share(
        self,
        ch: Channel,
        *,
        share_config: dict[str, Any] | None = None,
    ) -> None:
        req_id = self._share_controller.request_switch_share(ch, share_config)
        if req_id is None:
            return
        with self._io_lock:
            self._in_flight_actions.add("share_toggle")
        if self.controller.active_channel is ch:
            self.panel.set_share_state(True, pending=True, switching=True)

    def _on_share_result(
        self,
        ch_obj: object,
        req_id: int,
        ok: bool,
        msg: str,
    ) -> None:
        is_current, enabled, requester, switching = self._share_controller.consume_result_detail(
            ch_obj, req_id
        )
        if not self._share_controller.has_in_flight():
            with self._io_lock:
                self._in_flight_actions.discard("share_toggle")
        if self._shutting_down:
            return
        if not is_current:
            self._sync_active_share_state()
            return

        if ok and enabled:
            self._invite_manager.dismiss_channel(ch_obj)

        active = self.controller.active_channel
        if active is None or active is not ch_obj:
            # 目标频道不是当前活跃频道：绝不改动当前频道的共享按钮，仅同步活跃频道快照
            self._sync_active_share_state()
            if requester:
                ch_name = str(getattr(ch_obj, "name", "") or "")
                if ok:
                    if ch_name:
                        self.panel.set_status(
                            "已在频道「%s」应 %s 邀请开启屏幕共享" % (ch_name, requester)
                        )
                    else:
                        self.panel.set_status("已应 %s 邀请开启屏幕共享" % requester)
                else:
                    self.panel.set_status(msg or "屏幕共享操作失败", error=True)
            return

        snap = active.snapshot()
        can_share = snap.status == "receiving"
        if ok:
            self._last_share_window_status = ""
            self.panel.set_share_warning("")
            self.panel.set_share_state(
                enabled,
                pending=False,
                source_label=snap.share_source_label if enabled else "",
                quality_label=snap.share_quality_label if enabled else "",
                demand_active=snap.share_demand_active if enabled else True,
                connected=can_share,
            )
            if switching:
                if snap.share_source_label:
                    self.panel.set_status("已切换共享源：%s" % snap.share_source_label)
                else:
                    self.panel.set_status(msg or "已切换共享源")
            elif requester:
                self.panel.set_status("已应 %s 邀请开启屏幕共享" % requester)
            else:
                self.panel.set_status("已开启本机屏幕共享" if enabled else "已停止本机屏幕共享")
        else:
            actual = (
                getattr(ch_obj, "share_enabled", False) is True
                and getattr(ch_obj, "share_alive", False) is True
            )
            self.panel.set_share_state(
                actual,
                pending=False,
                source_label=snap.share_source_label if actual else "",
                quality_label=snap.share_quality_label if actual else "",
                demand_active=snap.share_demand_active if actual else True,
                connected=can_share,
            )
            self.panel.set_status(msg or "屏幕共享操作失败", error=True)

    def _on_member_share_result(self, ch_obj: object, ok: bool, err_msg: str) -> None:
        if self._shutting_down or self.controller.active_channel is not ch_obj:
            return
        if err_msg:
            self.panel.set_status(err_msg, error=True)
        elif ok:
            self.panel.set_status("已向队友发出屏幕共享邀请")
        else:
            self.panel.set_status("当前未连接或无法发送共享邀请", error=True)

    def _on_remove_channel_result(self, removed_obj: object, err_msg: str) -> None:
        with self._io_lock:
            self._in_flight_actions.discard(("remove", id(removed_obj)))
        if self._shutting_down:
            return
        if err_msg:
            self.panel.set_status(err_msg, error=True)

    def _persist_channels_async(self, err_prefix: str) -> None:
        """将频道配置落盘提交至单线程串行写盘队列，避免在 Qt 主线程阻塞文件锁与 fsync。"""
        if self._shutting_down:
            return
        with self._io_lock:
            self._pending_persist_count += 1

        def _work() -> None:
            try:
                self.controller.save_channels()
            except Exception as exc:
                get_logger().warning("%s: %s", err_prefix, exc)
                self._safe_emit(self.sig_persist_channels_error, "%s：%s" % (err_prefix, exc))
            finally:
                with self._io_lock:
                    if self._pending_persist_count > 0:
                        self._pending_persist_count -= 1

        try:
            self._persist_executor.submit(_work)
        except RuntimeError:
            with self._io_lock:
                if self._pending_persist_count > 0:
                    self._pending_persist_count -= 1

    def _on_persist_channels_error(self, err_msg: str) -> None:
        if self._shutting_down:
            return
        self.panel.set_status(err_msg, error=True)

    # ------------------------- 跨线程事件槽 -------------------------

    def _on_ui_wake(self) -> None:
        self.controller.drain_ui_queue()
        self._process_cert_confirm_requests()
        self._process_cred_requests()

    def _on_frame_signal(self, ch_obj: object) -> None:
        active = self.controller.active_channel
        if active is None or ch_obj is not active:
            return
        self._render_active_frame(active)

    def _on_status_signal(self, ch_obj: object) -> None:
        self._refresh_channels_and_overlay_text()
        active = self.controller.active_channel
        if active is not None and ch_obj is active:
            self._refresh_room(active)

    def _on_room_signal(self, ch_obj: object) -> None:
        active = self.controller.active_channel
        if active is not None and ch_obj is active:
            self._refresh_room(active)

    def _on_telemetry_tick(self) -> None:
        self.controller.drain_ui_queue()
        self._process_cert_confirm_requests()
        self._process_cred_requests()
        channels = list(self.controller.channels)
        if channels:
            self._dispatch_share_health(channels)
        active = self.controller.active_channel
        if active is not None:
            self._render_active_frame(active)
        self._refresh_channels_and_overlay_text()

    def _render_active_frame(self, ch: Channel) -> None:
        serial, frame = ch.get_frame()
        key = (self.controller.active_idx, serial)
        panel_active = self.panel.isVisible() and not self.panel.isMinimized()
        stage_active = self.stage.isVisible() and not self.stage.isMinimized()
        if frame is not None and key != self._last_drawn_serial:
            if self.overlay.show_frame(frame):
                self._last_drawn_serial = key
                shared_img = (
                    self.overlay.canvas.current_image() if (panel_active or stage_active) else None
                )
                if panel_active and shared_img is not None:
                    self.panel.set_preview_image(shared_img)
                if stage_active:
                    if shared_img is not None:
                        self.stage.set_image(shared_img)
                    else:
                        self.stage.show_frame(frame)
            else:
                if panel_active:
                    self.panel.set_preview_frame(frame)
                if stage_active:
                    self.stage.show_frame(frame)
        elif frame is not None and (panel_active or stage_active):
            shared_img = self.overlay.canvas.current_image()
            if (
                panel_active
                and shared_img is not None
                and self.panel.preview_canvas.current_image() is not shared_img
            ):
                self.panel.set_preview_image(shared_img)
            if stage_active:
                if shared_img is not None:
                    if self.stage.canvas.current_image() is not shared_img:
                        self.stage.set_image(shared_img)
                elif not self.stage.has_frame:
                    self.stage.show_frame(frame)
        elif frame is None:
            hint = self._placeholder_for_channel(ch)
            self.overlay.show_text(hint)
            if panel_active:
                self.panel.set_preview_image(None, placeholder=hint)
            if stage_active:
                self.stage.show_text(hint)

    def _placeholder_for_channel(self, ch: Channel) -> str:
        if ch.status == "kicked" or ch.kick_reason:
            reason = ch.kick_reason or "你已被房主移出房间"
            return "%s\n%s\n点击控制台「重新连接」可手动重连" % (ch.name, reason)
        if ch.status == "tls_blocked":
            if ch.tls_reason == "pin_mismatch":
                return "%s\n主机 TLS 证书已变更，等待核对指纹后恢复画面传输" % ch.name
            return "%s\n等待 TLS 证书信任确认后恢复画面传输" % ch.name
        if ch.auth_msg:
            return "%s\n%s" % (ch.name, ch.auth_msg)
        if ch.status == "connecting":
            return "正在连接 %s (%s)…" % (ch.name, ch.addr)
        if ch.status == "receiving":
            return "已连接 %s，等待首个画面帧…" % ch.name
        if ch.disconnect_reason:
            return "%s\n%s" % (ch.name, ch.disconnect_reason)
        return "频道 %s 未连接，自动重连中…" % ch.name

    @staticmethod
    def _resolve_source_name(
        ch: Channel | None,
        source_id: str,
        *,
        host_label: str = "房主",
    ) -> str:
        if not source_id or source_id == "local":
            return host_label
        if ch is not None:
            for member in ch.room_members:
                if member.id == source_id:
                    return member.name or member.addr or source_id
        return source_id

    def _refresh_channels_and_overlay_text(self) -> None:
        panel_active = self.panel.isVisible() and not self.panel.isMinimized()
        stage_active = self.stage.isVisible() and not self.stage.isMinimized()
        snaps: list[ChannelSnapshot] | None = None
        if panel_active:
            snaps = self.controller.get_snapshots()
            self.panel.set_channels(snaps, self.controller.active_idx)
        active = self.controller.active_channel
        if active is None:
            self._last_playback_announce_key = None
            self.overlay.show_text("请先在控制面板加入一个房间")
            self.overlay.update_status("未加入房间", "—")
            if stage_active:
                self.stage.show_text("请先在控制面板加入一个房间")
                self.stage.update_status("未加入房间", "—")
            return
        idx = self.controller.active_idx
        if snaps is not None and 0 <= idx < len(snaps):
            snap = snaps[idx]
        else:
            snap = active.snapshot()
        src_name = self._resolve_source_name(active, snap.watch_source, host_label="房主")
        if snap.fps > 0:
            lat_txt = "%.0fms" % snap.latency_ms if snap.latency_ms > 0 else "—"
            p95_txt = " P95:%.0f" % snap.latency_p95 if snap.latency_p95 > 0 else ""
            status_str = "%s · %s · %.0ffps · %s%s" % (
                snap.name,
                src_name,
                snap.fps,
                lat_txt,
                p95_txt,
            )
            warn = snap.backlog_ms >= 200.0
            playback_key = (id(active), snap.name, snap.watch_source, src_name, warn)
            prev_key = getattr(self, "_last_playback_announce_key", None)
            self._last_playback_announce_key = playback_key
            # 稳态 FPS/延迟刷新仅同步文本与无障碍描述，不每 500ms 重复播报；仅在播放态/频道/源/积压告警变化时温和播报。
            self.overlay.update_status(status_str, snap.codec_name, warn=warn, announce=False)
            if playback_key != prev_key:
                announce_msg = (
                    "%s · %s · 画面延迟积压" % (snap.name, src_name)
                    if warn
                    else "%s · %s · 播放中" % (snap.name, src_name)
                )
                get_announcer().announce(
                    self.overlay.status_label,
                    announce_msg,
                    urgency="polite",
                    force=True,
                )
            if stage_active:
                self.stage.update_status(status_str, snap.codec_name, warn=warn)
        else:
            self._last_playback_announce_key = None
            is_kicked = snap.kicked or snap.status == "kicked"
            is_tls_blocked = (not is_kicked) and snap.status == "tls_blocked"
            if is_kicked:
                status_text = snap.kick_reason or channel_status_label("kicked")
            elif is_tls_blocked:
                status_text = (
                    "证书已变更"
                    if snap.tls_reason == "pin_mismatch"
                    else "证书未信任"
                    if snap.tls_reason == "tofu_rejected"
                    else channel_status_label("tls_blocked")
                )
            else:
                status_text = (
                    snap.auth_msg
                    or (snap.disconnect_reason if snap.status == "disconnected" else "")
                    or channel_status_label(snap.status, auth_required=snap.auth_pending)
                )
            status_str = "%s · %s" % (snap.name, status_text)
            warn = (
                is_kicked
                or is_tls_blocked
                or bool(snap.auth_msg)
                or snap.auth_pending
                or snap.status == "auth"
                or (snap.status == "disconnected" and bool(snap.disconnect_reason))
            )
            self.overlay.update_status(status_str, "—", warn=warn)
            if stage_active:
                self.stage.update_status(status_str, "—", warn=warn)

    def _refresh_room(self, ch: Channel) -> None:
        self.panel.set_room(
            ch.room_name or ch.name,
            ch.room_members,
            ch.watch_source,
            connected=(ch.status == "receiving"),
        )

    def _refresh_all_views(self) -> None:
        self._refresh_channels_and_overlay_text()
        active = self.controller.active_channel
        if active is not None:
            self._refresh_room(active)
            self._render_active_frame(active)

    # ------------------------- 认证与共享邀请弹窗 -------------------------

    def _process_cert_confirm_requests(self) -> None:
        if self._cert_modal_open or self._cred_modal_open:
            return
        while True:
            try:
                ch, peer_fp, done, box = self.controller.cert_confirm_requests.get_nowait()
            except queue.Empty:
                return
            if done.is_set():
                continue
            if ch is not self.controller.active_channel or not ch.is_active:
                box["trusted"] = False
                box["deferred"] = True
                done.set()
                continue
            self._cert_modal_open = True
            try:
                dlg = CertConfirmDialog(
                    ch.name,
                    ch.addr,
                    peer_fp,
                    parent=self.panel if self.panel.isVisible() else None,
                )
                box["trusted"] = dlg.exec() == CertConfirmDialog.DialogCode.Accepted
            finally:
                done.set()
                self._cert_modal_open = False
            return

    def _process_cred_requests(self) -> None:
        if self._cred_modal_open:
            return
        while True:
            try:
                ch, done, box = self.controller.cred_requests.get_nowait()
            except queue.Empty:
                return
            if done.is_set():
                continue
            # 仅允许当前激活频道弹出模态认证框；后台频道进入待认证态并刷新图标徽章。
            if ch is not self.controller.active_channel or not ch.is_active:
                ch.mark_auth_pending()
                box["result"] = {"deferred": True}
                done.set()
                self._refresh_channels_and_overlay_text()
                continue
            self._cred_modal_open = True
            try:
                dlg = LoginDialog(
                    ch.name,
                    ch.addr,
                    initial_user=ch.username or ch._last_auth_user,
                    error_text=ch._auth_error_text or ch.auth_msg,
                    initial_mode=ch._last_auth_mode,
                    allow_register=ch.allow_register,
                    register_reason=ch.register_reason,
                    parent=self.panel if self.panel.isVisible() else None,
                )
                if dlg.exec() == LoginDialog.DialogCode.Accepted and dlg.result_creds is not None:
                    box["result"] = {"value": dlg.result_creds}
                else:
                    box["result"] = None
            finally:
                done.set()
                self._cred_modal_open = False
            return

    def _show_panel_status(self, msg: str, error: bool = False) -> None:
        self.panel.set_status(msg, error=error)

    def _show_share_invite(self, ch: Channel, requester: str) -> None:
        if self._shutting_down:
            return
        self._invite_manager.push_invite(ch, requester)

    def _on_invite_accepted(self, ch: Channel, requester: str) -> None:
        selection = self._open_share_picker(title_suffix="应 %s 邀请" % requester)
        if selection is None:
            self.panel.set_status("已取消响应 %s 的共享邀请" % requester)
            return
        cfg_dict = self.controller.set_share_settings(selection.to_config_dict())
        self._dispatch_set_share(ch, True, requester=requester, share_config=cfg_dict)

    def _on_invite_declined(self, _ch: Channel, requester: str) -> None:
        self.panel.set_status("已婉拒 %s 的共享请求" % requester)

    def _on_hotkeys_ready(self, registered: set[str], failed: list[str]) -> None:
        failed_list = list(failed)
        if failed_list:
            self.controller.post_ui(lambda: self._apply_hotkey_conflicts(failed_list))
        else:
            reg_count = len(registered)
            self.controller.post_ui(lambda: self._apply_hotkey_ready(reg_count))

    def _apply_hotkey_conflicts(self, failed: list[str]) -> None:
        self.panel.set_hotkey_conflicts(failed)
        self.panel.set_status(
            "部分热键被其他软件占用：%s（可通过系统托盘操作）" % "、".join(failed),
            error=True,
        )

    def _apply_hotkey_ready(self, registered_count: int) -> None:
        self.panel.set_hotkey_conflicts([])
        self.panel.set_status("已就绪 · %d 组全局热键生效" % registered_count)

    def _on_update_msg(self, msg: str) -> None:
        self._update_url = extract_url(msg) or ""
        head = hint_headline(msg)
        raw_ver = head.replace("有新版 ", "").split(" ")[0].strip() if head else ""
        ver = raw_ver.lstrip("vV")
        self.panel.set_update_available(ver or "新版本")
        self.panel.set_status(head or msg)

    # ------------------------- 面板交互槽 -------------------------

    def _on_select_channel(self, index: int) -> None:
        ch = self.controller.switch_channel(index)
        self._last_drawn_serial = (-1, -1)
        self._last_share_window_status = ""
        self.panel.set_share_warning("")
        self._sync_active_share_state()
        self._refresh_all_views()
        if ch is not None:
            self.panel.set_status("已切换到频道「%s」" % ch.name)

    def _on_add_channel(self) -> None:
        existing_addrs = [ch.addr for ch in self.controller.channels]
        dlg = QuickJoinDialog(parent=self.panel, existing_addrs=existing_addrs)
        if dlg.exec() != QuickJoinDialog.DialogCode.Accepted or dlg.result_channel is None:
            return
        name, addr = dlg.result_channel
        try:
            self.controller.add_channel(name, addr, cert_fp=dlg.result_cert_fp, persist=False)
        except ValueError as exc:
            self.panel.set_status(str(exc), error=True)
            return
        self._last_drawn_serial = (-1, -1)
        self._sync_active_share_state()
        self._refresh_all_views()
        self._sync_overlay_visibility()
        self.panel.set_status("已加入频道「%s」(%s)" % (name, addr))
        self._persist_channels_async("保存频道「%s」配置失败" % name)

    def _on_remove_channel(self, index: int) -> None:
        channels = list(self.controller.channels)
        if not channels:
            return
        idx = max(0, min(int(index), len(channels) - 1))
        target = channels[idx]
        reply = confirm_plain_question(
            self.panel,
            "确认移除频道",
            "确定要移除频道「%s」（%s）吗？\n该频道已保存的登录凭据也会一并清除。"
            % (target.name, target.addr),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        current_channels = list(self.controller.channels)
        if target not in current_channels:
            return
        removed = self.controller.detach_channel(current_channels.index(target))
        if removed is None:
            return
        ch_id = id(removed)
        remove_key = ("remove", ch_id)
        self._share_controller.invalidate_channel(removed)
        self._invite_manager.dismiss_channel(removed)
        if not self._share_controller.has_in_flight():
            with self._io_lock:
                self._in_flight_actions.discard("share_toggle")
        with self._io_lock:
            if remove_key in self._in_flight_actions:
                return
            self._in_flight_actions.add(remove_key)
            self._pending_source_reqs.pop(ch_id, None)
            self._source_gen.pop(ch_id, None)
        self._last_drawn_serial = (-1, -1)
        self._sync_active_share_state()
        self._refresh_all_views()
        if self.controller.active_channel is None:
            self._sync_overlay_visibility()
        self.panel.set_status("已移除频道「%s」" % removed.name)

        def _work() -> None:
            err_msg = ""
            try:
                self.controller.finalize_removed_channel(removed)
            except Exception as exc:
                err_msg = "清理频道「%s」失败：%s" % (removed.name, exc)
            self._safe_emit(self.sig_remove_channel_result, removed, err_msg)

        if not self._submit_io(_work):
            with self._io_lock:
                self._in_flight_actions.discard(remove_key)

    def _on_select_source(self, source_id: str) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        self._enqueue_source_request(active, "select", source_id, "已切换画面源：")

    def _on_request_member_share(self, member_id: str) -> None:
        active = self.controller.active_channel
        if active is None:
            return

        def _work() -> None:
            ok = False
            err_msg = ""
            try:
                ok = bool(active.request_member_share(member_id))
            except Exception as exc:
                err_msg = "发送共享邀请失败：%s" % exc
            self._safe_emit(self.sig_member_share_result, active, ok, err_msg)

        self._submit_io(_work)

    def _on_toggle_share(self, enabled: bool) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        if not enabled:
            self._last_share_window_status = ""
            self.panel.set_share_warning("")
            self._dispatch_set_share(active, False)
            return
        if active.status != "receiving":
            self._sync_active_share_state()
            self.panel.set_status("频道尚未连接，连接成功后可开启共享", error=True)
            return
        if self._share_controller.is_in_flight(active):
            return
        selection = self._open_share_picker(title_suffix=active.name)
        if selection is None:
            self._sync_active_share_state()
            self.panel.set_status("已取消屏幕共享")
            return
        self._last_share_window_status = ""
        self.panel.set_share_warning("")
        cfg_dict = self.controller.set_share_settings(selection.to_config_dict())
        self._dispatch_set_share(active, True, share_config=cfg_dict)

    def _on_switch_share_source(self) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        if not (active.share_enabled and active.share_alive):
            self._sync_active_share_state()
            return
        if self._share_controller.is_in_flight(active):
            return
        selection = self._open_share_picker(title_suffix=active.name)
        if selection is None:
            return
        self._last_share_window_status = ""
        self.panel.set_share_warning("")
        cfg_dict = self.controller.set_share_settings(selection.to_config_dict())
        self._dispatch_switch_share(active, share_config=cfg_dict)

    def _on_width_changed(self, width: int) -> None:
        sw = self.overlay.active_screen_width()
        actual = self.controller.set_display_width(width, screen_w=sw)
        self.overlay.set_display_width(actual)
        active = self.controller.active_channel
        if active is not None:
            self._last_drawn_serial = (-1, -1)
            self._render_active_frame(active)

    def _on_alpha_changed(self, alpha: float) -> None:
        actual = self.controller.set_alpha(alpha)
        self.overlay.set_alpha(actual)

    def _on_audio_muted_changed(self, muted: bool) -> None:
        val = self.controller.set_audio_muted(muted)
        self.overlay.set_audio_muted(val)
        self.panel.set_audio_muted_value(val)
        self.panel.set_status("伴音已%s" % ("静音" if val else "恢复"))

    def _toggle_audio_muted(self) -> None:
        self._on_audio_muted_changed(not self.controller.audio_muted)

    def _on_audio_volume_changed(self, volume: float) -> None:
        actual = self.controller.set_audio_volume(volume)
        self.panel.set_audio_volume_value(actual)

    def _on_preset_clicked(self, key: str) -> None:
        sw = self.overlay.active_screen_width()
        res = self.controller.apply_layout_preset(key, screen_w=sw)
        if res is None:
            return
        w, a = res
        self.panel.set_width_value(w)
        self.panel.set_alpha_value(a)
        self.overlay.set_display_width(w)
        self.overlay.set_alpha(a)
        active = self.controller.active_channel
        if active is not None:
            self._last_drawn_serial = (-1, -1)
            self._render_active_frame(active)

    def _on_click_through_changed(self, enabled: bool) -> None:
        val = self.controller.set_click_through(enabled)
        self.overlay.set_click_through(val)
        self._sync_tray_menu()
        self.panel.set_status("鼠标穿透已%s" % ("开启" if val else "关闭（可拖拽悬浮窗）"))

    def _on_overlay_position_changed(self, x: int, y: int) -> None:
        self.controller.set_overlay_pos((x, y))

    def _on_overlay_width_resized(self, width: int) -> None:
        sw = self.overlay.active_screen_width()
        actual = self.controller.set_display_width(width, screen_w=sw)
        self.panel.set_width_value(actual)
        if actual != self.overlay.display_width():
            self.overlay.set_display_width(actual)
        active = self.controller.active_channel
        if active is not None:
            self._last_drawn_serial = (-1, -1)
            self._render_active_frame(active)

    def _on_overlay_visible_changed(self, visible: bool) -> None:
        val = self.controller.set_overlay_visible(visible)
        self._sync_overlay_visibility()
        self._sync_tray_menu()
        self.panel.set_status("悬浮窗已%s" % ("显示" if val else "隐藏"))

    def _toggle_overlay_visible(self) -> None:
        new_val = not self.controller.overlay_visible
        self.panel.set_overlay_visible_value(new_val)
        self._on_overlay_visible_changed(new_val)

    def _on_panel_topmost_changed(self, enabled: bool) -> None:
        val = self.controller.set_panel_topmost(enabled)
        self._apply_panel_topmost(val)

    def _on_snap_overlay_corner(self, corner: str) -> None:
        pos = self.overlay.position_corner(corner)
        if pos is not None:
            self.panel.set_status("已将悬浮窗贴靠至 (%d, %d)" % (pos.x(), pos.y()))

    def _on_nudge_overlay_pos(self, dx: int, dy: int) -> None:
        pos = self.overlay.nudge_position(dx, dy)
        self.panel.set_status("已微调悬浮窗位置至 (%d, %d)" % (pos.x(), pos.y()))

    def _on_reset_overlay_pos(self) -> None:
        self.controller.set_overlay_pos(None)
        self.overlay.reset_position()
        self.panel.set_status("已将悬浮窗重置到屏幕右上角")

    def _on_hotkey_capture_changed(self, capturing: bool) -> None:
        """录制热键时暂停 Win32 全局热键监听，避免系统钩子抢先拦截按键；结束录制后重载。"""
        self._hotkey_capturing = bool(capturing)
        if self._hotkeys is None:
            return
        if self._hotkey_capturing:
            self._hotkeys.stop()
        else:
            self._hotkeys.reload(self.controller.hotkey_bindings)

    @staticmethod
    def _format_hotkey_validation_error(action: str, reason: str) -> str:
        """按 WCAG 2.2 SC 3.3.1/3.3.3 构造包含动作名、失败原因与修正建议的校验文案。"""
        act_name = HOTKEY_ACTION_LABELS.get(action, action)
        detail = (reason or "").strip()
        if "已被" in detail:
            return (
                "「%s」热键无效：%s。请改用其他组合键（如 Ctrl+Shift+F9），或先清除冲突动作的热键。"
                % (
                    act_name,
                    detail,
                )
            )
        return (
            "「%s」热键无效：%s。请使用「修饰键+主键」格式（例如 Ctrl+Alt+X 或 Ctrl+Shift+F9）。"
            % (
                act_name,
                detail or "格式不正确",
            )
        )

    def _on_hotkey_changed(self, action: str, key_str: str) -> None:
        try:
            canonical = self.controller.set_hotkey_binding(action, key_str)
        except ValueError as exc:
            detail_msg = self._format_hotkey_validation_error(action, str(exc))
            self.panel.show_hotkey_error(action, detail_msg, focus_target=True)
            self.panel.set_status("热键设置无效：%s" % exc, error=True, announce=False)
            return
        self.panel.set_hotkey_bindings(
            self.controller.effective_hotkey_bindings(),
            preserve_dirty_except=action,
        )
        if self._hotkeys is not None and not self._hotkey_capturing:
            self._hotkeys.reload(self.controller.hotkey_bindings)
        act_name = HOTKEY_ACTION_LABELS.get(action, action)
        if canonical:
            ok_msg = "已将「%s」热键更新为 %s" % (act_name, canonical)
        else:
            ok_msg = "已清除「%s」全局热键" % act_name
        self.panel.show_hotkey_success(action, ok_msg)
        self.panel.set_status(ok_msg, announce=False)

    def _on_hotkeys_reset(self) -> None:
        bindings = self.controller.reset_hotkey_bindings()
        self.panel.clear_hotkey_validation()
        self.panel.set_hotkey_bindings(bindings)
        if self._hotkeys is not None:
            self._hotkeys.reload(self.controller.hotkey_bindings)
        msg = "已恢复默认全局热键"
        self.panel.hotkey_validation_banner.show_success(msg, announce=True)
        self.panel.set_status(msg, announce=False)

    def _on_toggle_auto_update(self, enabled: bool) -> None:
        val = self.controller.set_update_check_enabled(enabled)
        self.panel.set_status("已开启启动自动检查更新" if val else "已关闭启动自动检查更新")

    def _start_manual_update_check(self, on_result: Callable[[ReleaseInfo], None]) -> bool:
        if self._update_check_in_flight or self._shutting_down:
            return False
        self._update_check_in_flight = True

        def _work() -> None:
            try:
                info = check_release("viewer", current=APP_VERSION, force=True)
            except Exception as exc:
                get_logger().info("手动检查更新异常（不影响使用）：%s", exc)
                info = {"update": False, "source": "none"}
            self._safe_emit(self.sig_manual_update_done, info, on_result)

        if not self._submit_io(_work):
            self._update_check_in_flight = False
            return False
        return True

    def _on_manual_update_done(self, info: object, on_result: object) -> None:
        self._update_check_in_flight = False
        if self._shutting_down:
            return
        data: ReleaseInfo = (
            cast(ReleaseInfo, info)
            if isinstance(info, dict)
            else {"update": False, "source": "none"}
        )
        if data.get("update"):
            tag = str(data.get("tag") or data.get("version") or "")
            url = str(data.get("url") or RELEASES_URL)
            self._on_update_msg("有新版 %s 可下载（GitHub Releases） - %s" % (tag, url))
        if callable(on_result):
            on_result(data)

    def _on_open_about(self) -> None:
        controller = getattr(self, "controller", None)
        auto_update = bool(controller.update_check_enabled) if controller is not None else False
        dlg = AboutDialog(
            version=APP_VERSION,
            links=[("GitHub 发布页", RELEASES_URL), ("常见问题 (FAQ)", FAQ_URL)],
            parent=self.panel,
            auto_update_enabled=auto_update,
            on_auto_update_toggled=self._on_toggle_auto_update,
            on_check_update=self._start_manual_update_check,
        )
        dlg.exec()

    def _on_copy_diag(self) -> None:
        text = build_report_text(
            self.controller.cfg,
            extra_text=self.controller.build_diag_summary(),
            role="viewer",
        )
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            self.panel.set_status("诊断摘要已复制到剪贴板")
        else:
            get_logger().info("诊断摘要:\n%s", text)

    def _on_export_diag(self) -> None:
        if self._diag_export_in_flight or self._shutting_down:
            return
        dest = QFileDialog.getExistingDirectory(self.panel, "选择诊断包保存目录")
        if not dest or self._shutting_down or self._diag_export_in_flight:
            return
        cfg = copy.deepcopy(self.controller.cfg)
        extra = self.controller.build_diag_summary()
        log_root = logs_dir()
        pid = os.getpid()

        self._diag_export_in_flight = True
        self.panel.set_diag_export_busy(True)
        self.panel.set_status("正在导出诊断包…")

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
                    role="viewer",
                )
                ok = True
                msg = "诊断包已导出：%s" % out.name
            except Exception as exc:
                fallback_text = build_report_text(cfg, extra_text=extra, role="viewer")
                msg = "打包失败（已复制文本诊断）：%s" % exc
            self._safe_emit(self.sig_diag_export_done, ok, msg, fallback_text)

        if not self._submit_io(_work):
            self._diag_export_in_flight = False
            self.panel.set_diag_export_busy(False)

    def _on_diag_export_done(self, ok: bool, msg: str, fallback_text: str) -> None:
        self._diag_export_in_flight = False
        self.panel.set_diag_export_busy(False)
        if self._shutting_down:
            return
        if not ok and fallback_text:
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(fallback_text)
        self.panel.set_status(msg, error=not ok)

    def _on_open_logs_dir(self) -> None:
        path = logs_dir()
        if not path:
            self.panel.set_status("日志目录不可用", error=True)
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self.panel.set_status("无法打开日志目录：%s" % path, error=True)
            return
        self.panel.set_status("已打开日志目录：%s" % path)

    def _on_open_update(self) -> None:
        if self._update_url:
            open_url(self._update_url)

    def _on_retry_auth(self) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        active.retry_auth()
        self._refresh_all_views()
        self.panel.set_status("正在为频道「%s」重新发起登录…" % active.name)

    def _on_reconnect_channel(self) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        active.reconnect()
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.set_status("正在重新连接频道「%s」…" % active.name)

    def _on_reconnect(self) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        active.wake_reconnect()
        self._refresh_all_views()
        self.panel.set_status("正在立即重连频道「%s」…" % active.name)

    def _on_switch_account(self) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        had_saved = bool(active.auth)
        active.switch_account(persist=False)
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.set_status("已清除频道「%s」登录凭据，请重新登录" % active.name)
        if had_saved:
            self._persist_channels_async("清除频道「%s」凭据写盘失败" % active.name)

    def _on_reverify_tls(self) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        had_pin = bool(active.cert_fp)
        active.reverify_certificate(persist=False)
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.set_status("正在重新验证频道「%s」的主机 TLS 证书…" % active.name)
        if had_pin:
            self._persist_channels_async("清除频道「%s」旧证书指纹写盘失败" % active.name)

    def _on_update_tls_pin(self) -> None:
        active = self.controller.active_channel
        if active is None or self._cert_modal_open or self._cred_modal_open:
            return
        snap = active.snapshot()
        if not snap.observed_peer_fp:
            self._on_reverify_tls()
            return
        self._cert_modal_open = True
        try:
            dlg = CertConfirmDialog(
                snap.name,
                snap.addr,
                snap.observed_peer_fp,
                previous_fingerprint=snap.pinned_fp,
                parent=self.panel if self.panel.isVisible() else None,
            )
            accepted = dlg.exec() == CertConfirmDialog.DialogCode.Accepted
        finally:
            self._cert_modal_open = False
        if not accepted:
            self.panel.set_status("已拒绝更新频道「%s」证书，连接保持暂停" % active.name)
            return
        try:
            active.update_cert_pin(snap.observed_peer_fp, persist=False)
        except ValueError as exc:
            self.panel.set_status("无法更新证书指纹：%s" % exc, error=True)
            return
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.set_status("已更新频道「%s」的固定 TLS 证书指纹，正在重新连接…" % active.name)
        self._persist_channels_async("保存频道「%s」新证书指纹写盘失败" % active.name)

    # ------------------------- 全局热键动作 -------------------------

    def _step_source(self, delta: int) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        self._enqueue_source_request(active, "step", delta, "快捷键切源：")

    def _toggle_click_through(self) -> None:
        new_val = not self.controller.click_through
        self.panel.set_click_through_value(new_val)
        self._on_click_through_changed(new_val)

    def show_panel(self) -> None:
        """恢复并激活控制面板窗口（兼容隐藏与最小化两种状态）。"""
        if self.panel.isMinimized():
            self.panel.showNormal()
        else:
            self.panel.show()
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.raise_()
        self.panel.activateWindow()
        self._sync_tray_menu()

    def toggle_panel(self) -> None:
        if self.panel.isVisible() and not self.panel.isMinimized():
            if self._is_tray_available():
                self.panel.hide()
                self._notify_hidden_to_tray()
            else:
                self.panel.showMinimized()
            self._sync_tray_menu()
        else:
            self.show_panel()

    def _toggle_share_by_hotkey(self) -> None:
        """全局热键一键启停屏幕共享：直接复用已保存的共享设置，不弹 SharePickerDialog。"""
        active = self.controller.active_channel
        if active is None:
            return
        if self._share_controller.is_in_flight(active):
            return
        snap = active.snapshot()
        if bool(snap.sharing):
            self._last_share_window_status = ""
            self._dispatch_set_share(active, False)
            return
        if snap.status != "receiving":
            self._sync_active_share_state()
            self.panel.set_status("频道尚未连接，连接成功后可开启共享", error=True)
            return
        cfg_dict = dict(self.controller.share_settings)
        self._dispatch_set_share(active, True, share_config=cfg_dict)

    def _dispatch_hotkey(self, action: str) -> None:
        if action == "prev_channel":
            self.controller.step_channel(-1)
            self._last_drawn_serial = (-1, -1)
            self._last_share_window_status = ""
            self.panel.set_share_warning("")
            self._sync_active_share_state()
            self._refresh_all_views()
        elif action == "next_channel":
            self.controller.step_channel(1)
            self._last_drawn_serial = (-1, -1)
            self._last_share_window_status = ""
            self.panel.set_share_warning("")
            self._sync_active_share_state()
            self._refresh_all_views()
        elif action == "prev_source":
            self._step_source(-1)
        elif action == "next_source":
            self._step_source(1)
        elif action == "toggle_click_through":
            self._toggle_click_through()
        elif action == "toggle_panel":
            self.toggle_panel()
        elif action == "toggle_overlay":
            self._toggle_overlay_visible()
        elif action == "toggle_stage_fullscreen":
            self.toggle_stage_fullscreen()
        elif action == "toggle_share":
            self._toggle_share_by_hotkey()
