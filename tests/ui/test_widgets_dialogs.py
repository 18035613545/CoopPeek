# -*- coding: utf-8 -*-
"""对话框、共享邀请非抢焦点条、观看端面板与共享端控制台基础交互测试。"""

import copy
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent
from PySide6.QtWidgets import QApplication, QLineEdit

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.runtime import HostRuntime
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.invite import make_invite
from cooppeek.protocol.messages import RoomMember
from cooppeek.ui.dialogs import (
    AboutDialog,
    AccountsDialog,
    LoginDialog,
    QuickJoinDialog,
    ShareInviteToast,
)
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import (
    AccessibilityAnnouncer,
    PillBadge,
    StatusBarMessage,
    StatusDot,
    ValidationBanner,
    get_announcer,
)
from cooppeek.viewer.channel import ChannelSnapshot


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


class TestDialogsAndPanels(unittest.TestCase):
    def test_quick_join_parses_cp3_invite_and_fills_room_name(self) -> None:
        dlg = QuickJoinDialog()
        self.addCleanup(dlg.close)
        code = make_invite("frp.example.com:20001", room_name="黑神话联机")
        dlg._input.setText(code)
        self.assertEqual(dlg._name.text(), "黑神话联机")
        dlg._on_submit()
        self.assertEqual(dlg.result_channel, ("黑神话联机", "frp.example.com:20001"))

    def test_login_dialog_validates_register_password_mismatch(self) -> None:
        dlg = LoginDialog("房1", "127.0.0.1:5700")
        self.addCleanup(dlg.close)
        dlg._tabs.setCurrentIndex(1)
        dlg._reg_user.setText("alice")
        dlg._reg_pwd.setText("pass1")
        dlg._reg_pwd2.setText("pass2")
        dlg._on_submit()
        self.assertIsNone(dlg.result_creds)
        self.assertIn("不一致", dlg._err.text())

    def test_accounts_dialog_add_and_remove(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        dlg = AccountsDialog(store)
        self.addCleanup(dlg.close)
        dlg._user_in.setText("bob")
        dlg._pwd_in.setText("secret123")
        dlg._on_add()
        self.assertEqual(store.count(), 1)
        dlg._list.setCurrentRow(0)
        dlg._on_delete()
        self.assertEqual(store.count(), 0)

    def test_share_invite_toast_does_not_steal_focus(self) -> None:
        toast = ShareInviteToast("小明", "主房", lambda: None, lambda: None)
        self.addCleanup(toast.close)
        self.assertTrue(toast.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertTrue(bool(toast.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))

    def test_about_dialog_renders_version(self) -> None:
        dlg = AboutDialog(version="3.0.0")
        self.addCleanup(dlg.close)
        self.assertIn("联机一眼", dlg.windowTitle())

    def test_viewer_panel_empty_and_populated_and_signal_blocking(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        # 空态应停在引导页 0
        panel.set_channels([], 0)
        self.assertEqual(panel._stage_stack.currentIndex(), 0)

        snap = ChannelSnapshot(
            name="主房",
            addr="127.0.0.1:5700",
            status="receiving",
            auth_msg="",
            fps=60.0,
            latency_ms=14.0,
            latency_p50=13.0,
            latency_p95=20.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队",
            member_count=2,
        )
        panel.set_channels([snap], 0)
        self.assertEqual(panel._stage_stack.currentIndex(), 1)
        panel.set_room(
            "小队",
            [RoomMember(id="viewer:2", name="小明", addr="1.2.3.4", sharing=False, watching="local", stale=False)],
            "local",
        )
        panel.set_preview_frame(np.zeros((90, 160, 3), dtype=np.uint8))
        self.assertTrue(panel.preview_canvas.has_frame)

        # 程序化更新滑块不得反向触发 sig_width_changed / sig_alpha_changed 形成死循环
        emitted: list[object] = []
        panel.sig_width_changed.connect(emitted.append)
        panel.sig_alpha_changed.connect(emitted.append)
        panel.set_width_value(640)
        panel.set_alpha_value(0.8)
        self.assertEqual(emitted, [])

    def test_host_console_binds_runtime_and_switches_pages(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        win = HostConsoleWindow(rt, monitors=["0: 全部屏幕 (1920x1080)"])
        self.addCleanup(win.close)
        for idx in range(5):
            win._select_page(idx)
            self.assertEqual(win._stack.currentIndex(), idx)
        win._on_poll()
        win.set_clients([("小明", "127.0.0.1", "1m", "500 KB/s", "20 MB", "正常", True)])
        self.assertEqual(win._clients_count_pill.text(), "1 人在线")


class TestAccessibilityWidgetsAndDialogs(unittest.TestCase):
    def setUp(self) -> None:
        get_announcer().reset()

    @staticmethod
    def _capture_events() -> tuple[list[tuple[object, QAccessible.Event]], object]:
        recorded: list[tuple[object, QAccessible.Event]] = []

        def _fake_update(ev: QAccessibleEvent) -> None:
            recorded.append((ev.object(), ev.type()))

        return recorded, patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update)

    def test_announcer_urgency_dedupe_and_headless_guard(self) -> None:
        now = [100.0]
        ann = AccessibilityAnnouncer(min_interval_s=1.0, clock=lambda: now[0])
        target = QLineEdit()
        self.addCleanup(target.close)

        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            self.assertTrue(ann.announce(target, "连接成功", urgency="polite"))
            # 短时间内相同消息应被去重
            self.assertFalse(ann.announce(target, "连接成功", urgency="polite"))
            # 超过去重窗口后允许再次播报
            now[0] = 101.5
            self.assertTrue(ann.announce(target, "连接成功", urgency="polite"))
            self.assertTrue(ann.announce(target, "连接失败", urgency="assertive"))

        self.assertEqual(
            [ev_type for _, ev_type in events],
            [
                QAccessible.Event.DescriptionChanged,
                QAccessible.Event.DescriptionChanged,
                QAccessible.Event.Alert,
            ],
        )

        # 无头环境若底层抛出异常不得向外传播
        with patch.object(QAccessible, "updateAccessibility", side_effect=RuntimeError("no AT-SPI")):
            self.assertTrue(ann.announce(target, "兜底测试", urgency="assertive", force=True))

    def test_validation_banner_and_status_bar_message(self) -> None:
        dlg = LoginDialog("房1", "127.0.0.1:5700")
        self.addCleanup(dlg.close)
        dlg.show()
        QApplication.processEvents()

        banner = ValidationBanner(dlg)
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            banner.show_error("用户名不能为空", target=dlg._login_user)
            self.assertTrue(banner.isVisible())
            self.assertTrue(banner.text().startswith("[错误]"))
            self.assertEqual(banner.severity(), "error")
            self.assertIs(banner.target_widget(), dlg._login_user)
            self.assertIs(dlg.focusWidget(), dlg._login_user)
            self.assertIn("[错误]", dlg._login_user.accessibleDescription())

            banner.show_success("操作已完成")
            self.assertTrue(banner.text().startswith("[成功]"))
            self.assertEqual(banner.severity(), "success")

        self.assertIn((banner, QAccessible.Event.Alert), events)
        self.assertIn((banner, QAccessible.Event.DescriptionChanged), events)

        sbar = StatusBarMessage("就绪", parent=dlg)
        events2, ctx2 = self._capture_events()
        with ctx2:  # type: ignore[attr-defined]
            dlg._login_pwd.setFocus()
            sbar.set_message("无法连接服务器", error=True)
            self.assertTrue(sbar.is_error())
            self.assertTrue(sbar.text().startswith("[错误]"))
            # 状态栏不得抢占焦点
            self.assertIs(dlg.focusWidget(), dlg._login_pwd)
            sbar.set_message("已重连", error=False)
            self.assertFalse(sbar.is_error())
            self.assertEqual(sbar.text(), "已重连")

        self.assertIn((sbar, QAccessible.Event.Alert), events2)
        self.assertIn((sbar, QAccessible.Event.DescriptionChanged), events2)

    def test_status_dot_and_pill_badge_accessible_names_and_markers(self) -> None:
        dot = StatusDot("offline")
        self.addCleanup(dot.close)
        self.assertTrue(bool(dot.accessibleName()))
        self.assertIn("离线", dot.accessibleName())

        badge = PillBadge("未连接", tone="neutral", show_tone_marker=True)
        self.addCleanup(badge.close)
        self.assertTrue(bool(badge.accessibleName()))

        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dot.set_state("error")
            self.assertIn("错误", dot.accessibleName())
            # 状态未变化时不重复发 NameChanged
            before_count = len(events)
            dot.set_state("error")
            self.assertEqual(len(events), before_count)

            badge.setText("密码错误")
            badge.set_tone("error")
            self.assertTrue(badge.text().startswith("[错误]"))
            self.assertIn("错误", badge.accessibleName())
            self.assertIn("密码错误", badge.accessibleName())

            badge.setText("正在连接")
            badge.set_tone("busy")
            self.assertTrue(badge.text().startswith("[提示]"))
            self.assertIn("处理中", badge.accessibleName())

        self.assertIn((dot, QAccessible.Event.NameChanged), events)
        self.assertIn((badge, QAccessible.Event.NameChanged), events)

    def test_login_dialog_field_validation_focus_and_alerts(self) -> None:
        dlg = LoginDialog("房1", "127.0.0.1:5700")
        self.addCleanup(dlg.close)
        dlg.show()
        QApplication.processEvents()

        # 1. 登录页：空用户名
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._login_pwd.setFocus()
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._login_user)
        self.assertTrue(dlg._err.text().startswith("[错误]"))
        self.assertIn("用户名", dlg._err.text())
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

        # 2. 登录页：空密码
        dlg._login_user.setText("alice")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._login_pwd)
        self.assertTrue(dlg._err.text().startswith("[错误]"))
        self.assertIn("密码", dlg._err.text())
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

        # 3. 注册页：空用户名、空密码、空确认密码、密码不一致
        dlg._tabs.setCurrentIndex(1)
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._reg_user)
        self.assertIn("用户名", dlg._err.text())
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

        dlg._reg_user.setText("alice")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._reg_pwd)
        self.assertIn("密码", dlg._err.text())
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

        dlg._reg_pwd.setText("secret1")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._reg_pwd2)
        self.assertIn("确认密码", dlg._err.text())
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

        dlg._reg_pwd2.setText("secret2")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._reg_pwd2)
        self.assertIn("确认密码", dlg._err.text())
        self.assertIn("不一致", dlg._err.text())
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

    def test_quick_join_dialog_validation_and_live_preview_announcements(self) -> None:
        dlg = QuickJoinDialog()
        self.addCleanup(dlg.close)
        dlg.show()
        QApplication.processEvents()

        # 空提交聚焦输入框并播报 Alert
        dlg._name.setFocus()
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._input)
        self.assertTrue(dlg._err.text().startswith("[错误]"))
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

        # 非法 CP3: 邀请码提交聚焦输入框并播报 Alert
        dlg._name.setFocus()
        dlg._input.setText("CP3:invalid_payload")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_submit()
        self.assertIs(dlg.focusWidget(), dlg._input)
        self.assertTrue(dlg._err.text().startswith("[错误]"))
        self.assertIn((dlg._err, QAccessible.Event.Alert), events)

        # 有效 CP3: 解析预览温和播报且不抢占焦点
        dlg._name.setFocus()
        code = make_invite("frp.example.com:20001", room_name="黑神话联机")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._input.setText(code)
        self.assertIs(dlg.focusWidget(), dlg._name)
        self.assertIn((dlg._preview, QAccessible.Event.DescriptionChanged), events)

    def test_accounts_dialog_error_and_success_announcements(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        dlg = AccountsDialog(store)
        self.addCleanup(dlg.close)
        dlg.show()
        QApplication.processEvents()

        # 空用户名
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._pwd_in.setFocus()
            dlg._on_add()
        self.assertIs(dlg.focusWidget(), dlg._user_in)
        self.assertTrue(dlg._msg.text().startswith("[错误]"))
        self.assertIn("用户名", dlg._msg.text())
        self.assertIn((dlg._msg, QAccessible.Event.Alert), events)

        # 空密码
        dlg._user_in.setText("bob")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_add()
        self.assertIs(dlg.focusWidget(), dlg._pwd_in)
        self.assertTrue(dlg._msg.text().startswith("[错误]"))
        self.assertIn("密码", dlg._msg.text())
        self.assertIn((dlg._msg, QAccessible.Event.Alert), events)

        # 添加成功
        dlg._pwd_in.setText("secret123")
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_add()
        self.assertTrue(dlg._msg.text().startswith("[成功]"))
        self.assertIn((dlg._msg, QAccessible.Event.DescriptionChanged), events)

        # 未选择直接删除 -> 聚焦列表并报错
        dlg._list.setCurrentRow(-1)
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_delete()
        self.assertIs(dlg.focusWidget(), dlg._list)
        self.assertTrue(dlg._msg.text().startswith("[错误]"))
        self.assertIn((dlg._msg, QAccessible.Event.Alert), events)

        # 选中删除 -> 成功播报
        dlg._list.setCurrentRow(0)
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            dlg._on_delete()
        self.assertTrue(dlg._msg.text().startswith("[成功]"))
        self.assertIn((dlg._msg, QAccessible.Event.DescriptionChanged), events)

    def test_viewer_panel_status_and_topbar_auth_error_without_focus_theft(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.show()
        QApplication.processEvents()

        panel._width_slider.setFocus()
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            panel.set_status("连接超时", error=True)
        self.assertTrue(panel._status_bar_label.text().startswith("[错误]"))
        self.assertIs(panel.focusWidget(), panel._width_slider)
        self.assertIn((panel._status_bar_label, QAccessible.Event.Alert), events)

        snap = ChannelSnapshot(
            name="主房",
            addr="127.0.0.1:5700",
            status="disconnected",
            auth_msg="密码错误",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=False,
            codec_name="—",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队",
            member_count=0,
        )
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            panel.set_channels([snap], 0)
            first_alerts = [e for e in events if e == (panel._badge_status, QAccessible.Event.Alert)]
            # 重复刷新相同错误态不得重复播报
            panel.set_channels([snap], 0)
            second_alerts = [e for e in events if e == (panel._badge_status, QAccessible.Event.Alert)]

        self.assertEqual(len(first_alerts), 1)
        self.assertEqual(len(second_alerts), 1)
        self.assertTrue(panel._badge_status.text().startswith("[错误]"))
        self.assertIs(panel.focusWidget(), panel._width_slider)

    def test_host_console_status_and_poll_deduplication(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        win = HostConsoleWindow(rt, monitors=["0: 全部屏幕 (1920x1080)"])
        self.addCleanup(win.close)
        win.show()
        QApplication.processEvents()

        win._room_name_in.setFocus()
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            win.set_status("保存配置失败", error=True)
        self.assertTrue(win._status_lbl.text().startswith("[错误]"))
        self.assertIs(win.focusWidget(), win._room_name_in)
        self.assertIn((win._status_lbl, QAccessible.Event.Alert), events)

        # 首次轮询同步初始状态；连续多次相同快照轮询不得重复发无障碍事件
        win._on_poll()
        events2, ctx2 = self._capture_events()
        with ctx2:  # type: ignore[attr-defined]
            win._on_poll()
            win._on_poll()
        self.assertEqual(events2, [])

    def test_share_invite_toast_announces_politely_without_activating(self) -> None:
        toast = ShareInviteToast("小明", "主房", lambda: None, lambda: None)
        self.addCleanup(toast.close)
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            toast.show_corner()
        self.assertTrue(toast.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertTrue(bool(toast.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))
        self.assertIn("小明", toast.accessibleName())
        self.assertIn("主房", toast.accessibleName())
        self.assertIn((toast, QAccessible.Event.DescriptionChanged), events)


if __name__ == "__main__":
    unittest.main()
