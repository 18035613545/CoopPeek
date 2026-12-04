# -*- coding: utf-8 -*-
"""对话框、共享邀请非抢焦点条、观看端面板与共享端控制台基础交互测试。"""

import copy
import os
import tempfile
import unittest

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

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


if __name__ == "__main__":
    unittest.main()
