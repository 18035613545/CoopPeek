# -*- coding: utf-8 -*-
"""观看端事件驱动 PySide6 应用壳：将网络/解码事件经队列信号零轮询投递至主线程。"""

from __future__ import annotations

import queue
import sys
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from cooppeek.core.constants import APP_VERSION
from cooppeek.core.diag import build_report_text
from cooppeek.core.logging import get_logger
from cooppeek.core.update import extract_url, hint_headline, open_url, start_background_check
from cooppeek.ui.dialogs import AboutDialog, LoginDialog, QuickJoinDialog, ShareInviteToast
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.theme import apply_theme
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.viewer.channel import Channel, ChannelSnapshot
from cooppeek.viewer.controller import ViewerController, compute_panel_geometry
from cooppeek.viewer.hotkeys import HotkeyManager


def ensure_qt_app(argv: list[str] | None = None) -> QApplication:
    """获取或创建进程唯一 QApplication，并应用 v3 主题。"""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(argv if argv is not None else sys.argv)
    apply_theme(app)
    return app


class ViewerApp(QObject):
    """观看端主装配壳：协调控制器、悬浮窗、三栏控制台与全局热键。"""

    sig_ui_wake = Signal()
    sig_frame = Signal(object)
    sig_status = Signal(object)
    sig_room = Signal(object)
    sig_update_msg = Signal(str)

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
        self._invite_toasts: list[ShareInviteToast] = []
        self._invite_seq = 0
        self._cred_modal_open = False

        # 主界面组件
        self.overlay = OverlayWindow(
            title="等待连接频道…",
            on_toggle_panel=self.toggle_panel,
            on_next_source=lambda: self._step_source(1),
            on_toggle_click_through=self._toggle_click_through,
        )
        self.panel = ViewerPanelWindow()

        # 绑定跨线程事件驱动钩子（全部通过 QueuedConnection 回到 Qt 主线程）
        self.sig_ui_wake.connect(self._on_ui_wake, Qt.ConnectionType.QueuedConnection)
        self.sig_frame.connect(self._on_frame_signal, Qt.ConnectionType.QueuedConnection)
        self.sig_status.connect(self._on_status_signal, Qt.ConnectionType.QueuedConnection)
        self.sig_room.connect(self._on_room_signal, Qt.ConnectionType.QueuedConnection)
        self.sig_update_msg.connect(self._on_update_msg, Qt.ConnectionType.QueuedConnection)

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
        self.panel.sig_width_changed.connect(self._on_width_changed)
        self.panel.sig_alpha_changed.connect(self._on_alpha_changed)
        self.panel.sig_preset_clicked.connect(self._on_preset_clicked)
        self.panel.sig_click_through_toggled.connect(self._on_click_through_changed)
        self.panel.sig_panel_topmost_toggled.connect(self._on_panel_topmost_changed)
        self.panel.sig_toggle_panel.connect(self.toggle_panel)
        self.panel.sig_nudge_overlay_pos.connect(self._on_nudge_overlay_pos)
        self.panel.sig_reset_overlay_pos.connect(self._on_reset_overlay_pos)
        self.panel.sig_open_about.connect(self._on_open_about)
        self.panel.sig_copy_diag.connect(self._on_copy_diag)
        self.panel.sig_open_update.connect(self._on_open_update)
        self.panel.sig_retry_auth.connect(self._on_retry_auth)
        self.panel.sig_switch_account.connect(self._on_switch_account)

        # 低频遥测定时器（仅用于刷新 FPS/延迟/共享健康，非画面轮询）
        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.setInterval(500)
        self._telemetry_timer.timeout.connect(self._on_telemetry_tick)

        self._hotkeys: HotkeyManager | None = None
        if self._enable_hotkeys:
            self._hotkeys = HotkeyManager(
                dispatch=self._post_hotkey,
                on_ready=self._on_hotkeys_ready,
            )

        self._apply_initial_appearance()

    def _post_hotkey(self, act: str) -> None:
        self.controller.post_ui(lambda: self._dispatch_hotkey(act))

    # ------------------------- 初始化与运行 -------------------------

    def _apply_initial_appearance(self) -> None:
        self.overlay.set_display_width(self.controller.display_width)
        self.overlay.set_alpha(self.controller.alpha)
        self.overlay.set_click_through(self.controller.click_through)

        self.panel.set_width_value(self.controller.display_width)
        self.panel.set_alpha_value(self.controller.alpha)
        self.panel.set_click_through_value(self.controller.click_through)
        self.panel.set_panel_topmost_value(self.controller.panel_topmost)
        self._apply_panel_topmost(self.controller.panel_topmost)

    def _apply_panel_topmost(self, enabled: bool) -> None:
        was_visible = self.panel.isVisible()
        pos = self.panel.pos()
        self.panel.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(enabled))
        if was_visible:
            self.panel.show()
            self.panel.move(pos)

    def _position_windows(self) -> None:
        self.overlay.position_top_right()
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        screen_rect = (geo.left(), geo.top(), geo.width(), geo.height())
        ov_rect = self.overlay.float_rect()
        x, y, w, h = compute_panel_geometry(
            screen_rect,
            ov_rect,
            (self.panel.width(), self.panel.height()),
        )
        self.panel.resize(w, h)
        self.panel.move(x, y)

    def run(self, splash: SplashWindow | None = None) -> int:
        app = ensure_qt_app()
        app.aboutToQuit.connect(self.shutdown)

        self._refresh_all_views()
        self.overlay.show()
        self.panel.show()
        self._position_windows()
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
        self._telemetry_timer.stop()
        if self._hotkeys is not None:
            self._hotkeys.stop()
        for toast in list(self._invite_toasts):
            try:
                toast.close()
            except Exception:
                pass
        self._invite_toasts.clear()
        self.panel.clear_share_invites()
        self.controller.shutdown()

    # ------------------------- 跨线程事件槽 -------------------------

    def _on_ui_wake(self) -> None:
        self.controller.drain_ui_queue()
        self._process_cred_requests()

    def _on_frame_signal(self, ch_obj: object) -> None:
        active = self.controller.active_channel
        if active is None or ch_obj is not active:
            return
        self._render_active_frame(active)

    def _on_status_signal(self, _ch_obj: object) -> None:
        self._refresh_channels_and_overlay_text()

    def _on_room_signal(self, ch_obj: object) -> None:
        active = self.controller.active_channel
        if active is not None and ch_obj is active:
            self._refresh_room(active)

    def _on_telemetry_tick(self) -> None:
        self.controller.drain_ui_queue()
        self._process_cred_requests()
        active = self.controller.active_channel
        if active is not None:
            err = active.check_share_health()
            if err:
                self.panel.set_share_state(False)
                self.panel.set_status("本机屏幕共享已停止：%s" % err, error=True)
            self._render_active_frame(active)
        self._refresh_channels_and_overlay_text()

    def _render_active_frame(self, ch: Channel) -> None:
        serial, frame = ch.get_frame()
        key = (self.controller.active_idx, serial)
        if frame is not None and key != self._last_drawn_serial:
            if self.overlay.show_frame(frame):
                self._last_drawn_serial = key
            if self.panel.isVisible():
                self.panel.set_preview_frame(frame)
        elif frame is None:
            hint = self._placeholder_for_channel(ch)
            self.overlay.show_text(hint)
            if self.panel.isVisible():
                self.panel.set_preview_frame(None, placeholder=hint)

    def _placeholder_for_channel(self, ch: Channel) -> str:
        if ch.auth_msg:
            return "%s\n%s" % (ch.name, ch.auth_msg)
        if ch.status == "connecting":
            return "正在连接 %s (%s)…" % (ch.name, ch.addr)
        if ch.status == "receiving":
            return "已连接 %s，等待首个画面帧…" % ch.name
        return "频道 %s 未连接，自动重连中…" % ch.name

    def _refresh_channels_and_overlay_text(self) -> None:
        panel_active = self.panel.isVisible() and not self.panel.isMinimized()
        snaps: list[ChannelSnapshot] | None = None
        if panel_active:
            snaps = self.controller.get_snapshots()
            self.panel.set_channels(snaps, self.controller.active_idx)
        active = self.controller.active_channel
        if active is None:
            self.overlay.show_text("请先在控制面板加入一个房间")
            self.overlay.update_status("未加入房间", "—")
            return
        idx = self.controller.active_idx
        if snaps is not None and 0 <= idx < len(snaps):
            snap = snaps[idx]
        else:
            snap = active.snapshot()
        src_name = "房主" if snap.watch_source == "local" else snap.watch_source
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
            self.overlay.update_status(
                status_str,
                snap.codec_name,
                warn=(snap.backlog_ms >= 200.0),
            )
        else:
            self.overlay.update_status(
                "%s · %s" % (snap.name, snap.auth_msg or snap.status),
                "—",
                warn=bool(snap.auth_msg),
            )

    def _refresh_room(self, ch: Channel) -> None:
        self.panel.set_room(ch.room_name or ch.name, ch.room_members, ch.watch_source)

    def _refresh_all_views(self) -> None:
        self._refresh_channels_and_overlay_text()
        active = self.controller.active_channel
        if active is not None:
            self._refresh_room(active)
            self._render_active_frame(active)

    # ------------------------- 认证与共享邀请弹窗 -------------------------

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
        self._invite_seq += 1
        invite_id = "invite:%d" % self._invite_seq
        settled = False
        toast_ref: list[ShareInviteToast] = []

        def _cleanup() -> None:
            self.panel.dismiss_share_invite(invite_id)
            if toast_ref:
                toast = toast_ref[0]
                if toast in self._invite_toasts:
                    self._invite_toasts.remove(toast)
                try:
                    toast.close()
                except Exception:
                    pass

        def _accept() -> None:
            nonlocal settled
            if settled:
                return
            settled = True
            _cleanup()
            ch.set_share(True)
            self.panel.set_share_state(True)
            self.panel.set_status("已应 %s 邀请开启屏幕共享" % requester)

        def _decline() -> None:
            nonlocal settled
            if settled:
                return
            settled = True
            _cleanup()
            self.panel.set_status("已婉拒 %s 的共享请求" % requester)

        # 同步在控制台镜像可聚焦横幅，确保不抢游戏焦点的同时支持纯键盘响应
        self.panel.add_share_invite(invite_id, requester, ch.name, _accept, _decline)
        toast = ShareInviteToast(requester, ch.name, _accept, _decline)
        toast_ref.append(toast)
        self._invite_toasts.append(toast)
        toast.show_corner()

    def _on_hotkeys_ready(self, registered: set[str], failed: list[str]) -> None:
        if failed:
            self.controller.post_ui(
                lambda: self.panel.set_status(
                    "部分热键被其他软件占用：%s" % "、".join(failed), error=True
                )
            )
        else:
            self.controller.post_ui(
                lambda: self.panel.set_status("已就绪 · %d 组全局热键生效" % len(registered))
            )

    def _on_update_msg(self, msg: str) -> None:
        self._update_url = extract_url(msg) or ""
        head = hint_headline(msg)
        self.panel.set_update_available(head.replace("有新版 ", "").split(" ")[0] if head else "新版本")
        self.panel.set_status(head or msg)

    # ------------------------- 面板交互槽 -------------------------

    def _on_select_channel(self, index: int) -> None:
        ch = self.controller.switch_channel(index)
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        if ch is not None:
            self.panel.set_status("已切换到频道「%s」" % ch.name)

    def _on_add_channel(self) -> None:
        dlg = QuickJoinDialog(parent=self.panel)
        if dlg.exec() != QuickJoinDialog.DialogCode.Accepted or dlg.result_channel is None:
            return
        name, addr = dlg.result_channel
        try:
            self.controller.add_channel(name, addr)
        except ValueError as exc:
            self.panel.set_status(str(exc), error=True)
            return
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.set_status("已加入频道「%s」(%s)" % (name, addr))

    def _on_remove_channel(self, index: int) -> None:
        removed = self.controller.remove_channel(index)
        if removed is None:
            return
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.set_status("已移除频道「%s」" % removed.name)

    def _on_select_source(self, source_id: str) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        active.switch_source(source_id)
        self._last_drawn_serial = (-1, -1)
        self._refresh_room(active)
        self.panel.set_status("已切换画面源：%s" % ("房主画面" if source_id == "local" else source_id))

    def _on_request_member_share(self, member_id: str) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        if active.request_member_share(member_id):
            self.panel.set_status("已向队友发出屏幕共享邀请")
        else:
            self.panel.set_status("当前未连接或无法发送共享邀请", error=True)

    def _on_toggle_share(self, enabled: bool) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        active.set_share(enabled)
        self.panel.set_share_state(enabled)
        self.panel.set_status("已开启本机屏幕共享" if enabled else "已停止本机屏幕共享")

    def _on_width_changed(self, width: int) -> None:
        screen = QGuiApplication.primaryScreen()
        sw = screen.availableGeometry().width() if screen is not None else None
        actual = self.controller.set_display_width(width, screen_w=sw)
        self.overlay.set_display_width(actual)
        active = self.controller.active_channel
        if active is not None:
            self._last_drawn_serial = (-1, -1)
            self._render_active_frame(active)

    def _on_alpha_changed(self, alpha: float) -> None:
        actual = self.controller.set_alpha(alpha)
        self.overlay.set_alpha(actual)

    def _on_preset_clicked(self, key: str) -> None:
        screen = QGuiApplication.primaryScreen()
        sw = screen.availableGeometry().width() if screen is not None else None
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
        self.panel.set_status("鼠标穿透已%s" % ("开启" if val else "关闭（可拖拽悬浮窗）"))

    def _on_panel_topmost_changed(self, enabled: bool) -> None:
        val = self.controller.set_panel_topmost(enabled)
        self._apply_panel_topmost(val)

    def _on_nudge_overlay_pos(self, dx: int, dy: int) -> None:
        pos = self.overlay.nudge_position(dx, dy)
        self.panel.set_status("已微调悬浮窗位置至 (%d, %d)" % (pos.x(), pos.y()))

    def _on_reset_overlay_pos(self) -> None:
        self.overlay.reset_position()
        self.panel.set_status("已将悬浮窗重置到屏幕右上角")

    def _on_open_about(self) -> None:
        dlg = AboutDialog(
            version=APP_VERSION,
            links=[("GitHub 发布页", "https://github.com/dly2303/teamview/releases")],
            parent=self.panel,
        )
        dlg.exec()

    def _on_copy_diag(self) -> None:
        text = build_report_text(self.controller.cfg, extra_text=self.controller.build_diag_summary())
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            self.panel.set_status("诊断摘要已复制到剪贴板")
        else:
            get_logger().info("诊断摘要:\n%s", text)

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

    def _on_switch_account(self) -> None:
        active = self.controller.active_channel
        if active is None:
            return
        active.switch_account()
        self._last_drawn_serial = (-1, -1)
        self._refresh_all_views()
        self.panel.set_status("已清除频道「%s」登录凭据，请重新登录" % active.name)

    # ------------------------- 全局热键动作 -------------------------

    def _step_source(self, delta: int) -> None:
        target = self.controller.step_source(delta)
        active = self.controller.active_channel
        if active is not None and target is not None:
            self._last_drawn_serial = (-1, -1)
            self._refresh_room(active)
            self.panel.set_status("快捷键切源：%s" % ("房主画面" if target == "local" else target))

    def _toggle_click_through(self) -> None:
        new_val = not self.controller.click_through
        self.panel.set_click_through_value(new_val)
        self._on_click_through_changed(new_val)

    def toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.panel.hide()
        else:
            self.panel.show()
            self._refresh_all_views()
            self.panel.raise_()
            self.panel.activateWindow()

    def _dispatch_hotkey(self, action: str) -> None:
        if action == "prev_channel":
            self.controller.step_channel(-1)
            self._last_drawn_serial = (-1, -1)
            self._refresh_all_views()
        elif action == "next_channel":
            self.controller.step_channel(1)
            self._last_drawn_serial = (-1, -1)
            self._refresh_all_views()
        elif action == "prev_source":
            self._step_source(-1)
        elif action == "next_source":
            self._step_source(1)
        elif action == "toggle_click_through":
            self._toggle_click_through()
        elif action == "toggle_panel":
            self.toggle_panel()
