# -*- coding: utf-8 -*-
"""对话框、共享邀请非抢焦点条、观看端面板与共享端控制台基础交互测试。"""

import copy
import os
import tempfile
import time
import unittest
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent, QColor, QImage, QPainter
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QWidget,
)

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.core.update import FAQ_URL, RELEASES_URL, ReleaseInfo
from cooppeek.host.runtime import HostRuntime
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.invite import make_invite
from cooppeek.protocol.messages import RoomMember, RoomState
from cooppeek.ui import tokens as T
from cooppeek.ui.dialogs import (
    AboutDialog,
    AccountsDialog,
    LoginDialog,
    QuickJoinDialog,
    ShareInviteToast,
)
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.theme import build_qss
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import (
    AccessibilityAnnouncer,
    ChannelRailButton,
    IconButton,
    LabeledField,
    MemberRow,
    PillBadge,
    SourceRow,
    StatusBarMessage,
    StatusDot,
    ToggleSwitch,
    ValidationBanner,
    VideoCanvas,
    bind_accessible_label,
    get_announcer,
)
from cooppeek.viewer.channel import ChannelSnapshot
from cooppeek.viewer.hotkeys import HOTKEY_ACTION_LABELS, HOTKEY_SPECS


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


def _pump_until(pred: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.005)
    QApplication.processEvents()
    return bool(pred())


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
        self.assertTrue(_pump_until(lambda: not dlg._busy and store.count() == 1))
        self.assertEqual(store.count(), 1)
        dlg._list.setCurrentRow(0)
        with patch(
            "cooppeek.ui.dialogs.confirm_plain_question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            dlg._on_delete()
        self.assertTrue(_pump_until(lambda: not dlg._busy and store.count() == 0))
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

    def test_about_dialog_callers_use_canonical_releases_url(self) -> None:
        expected_links = [("GitHub 发布页", RELEASES_URL), ("常见问题 (FAQ)", FAQ_URL)]
        # 1. ViewerApp._on_open_about
        with patch("cooppeek.ui.viewer_app.AboutDialog") as mock_about:
            dummy_viewer = SimpleNamespace(
                panel=None,
                controller=SimpleNamespace(update_check_enabled=True),
                _on_toggle_auto_update=lambda _v: None,
                _start_manual_update_check=lambda _cb: True,
            )
            ViewerApp._on_open_about(dummy_viewer)  # type: ignore[arg-type]
            mock_about.assert_called_once()
            self.assertEqual(mock_about.call_args.kwargs["links"], expected_links)
            self.assertTrue(mock_about.call_args.kwargs["auto_update_enabled"])
            self.assertIs(
                mock_about.call_args.kwargs["on_auto_update_toggled"],
                dummy_viewer._on_toggle_auto_update,
            )
            self.assertIs(
                mock_about.call_args.kwargs["on_check_update"],
                dummy_viewer._start_manual_update_check,
            )
            mock_about.return_value.exec.assert_called_once_with()

        # 2. HostConsoleWindow._on_open_about
        win = HostConsoleWindow(runtime=None, monitors=["0: 全部屏幕 (1920x1080)"])
        self.addCleanup(win.close)
        with patch("cooppeek.ui.host_console.AboutDialog") as mock_about:
            win._on_open_about()
            mock_about.assert_called_once()
            self.assertEqual(mock_about.call_args.kwargs["links"], expected_links)
            self.assertIs(mock_about.call_args.kwargs["parent"], win)
            self.assertFalse(mock_about.call_args.kwargs["auto_update_enabled"])
            mock_about.return_value.exec.assert_called_once_with()

        # 3. scripts.ui_shots.shot_about_dialog
        from scripts import ui_shots

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with (
            patch("cooppeek.ui.dialogs.AboutDialog") as mock_about,
            patch.object(ui_shots, "_save", return_value=True) as mock_save,
        ):
            self.assertTrue(ui_shots.shot_about_dialog(tmp.name))
            mock_about.assert_called_once()
            self.assertEqual(mock_about.call_args.kwargs["links"], expected_links)
            mock_save.assert_called_once()

        # 4. 点击关于对话框发布页与 FAQ 按钮应打开对应 canonical URL
        dlg = AboutDialog(version="3.0.0", links=expected_links)
        self.addCleanup(dlg.close)
        release_btns = [b for b in dlg.findChildren(QPushButton) if b.text() == "GitHub 发布页"]
        faq_btns = [b for b in dlg.findChildren(QPushButton) if b.text() == "常见问题 (FAQ)"]
        self.assertEqual(len(release_btns), 1)
        self.assertEqual(len(faq_btns), 1)
        with patch("cooppeek.ui.dialogs.open_url") as mock_open:
            release_btns[0].click()
            faq_btns[0].click()
            self.assertEqual(
                [c.args[0] for c in mock_open.call_args_list],
                [RELEASES_URL, FAQ_URL],
            )

    def test_about_dialog_update_toggle_and_manual_check_states(self) -> None:
        toggled: list[bool] = []
        pending_cb: list[Callable[[ReleaseInfo], None]] = []

        def _trigger(cb: Callable[[ReleaseInfo], None]) -> bool:
            pending_cb.append(cb)
            return True

        dlg = AboutDialog(
            version="3.0.0",
            links=[("GitHub 发布页", RELEASES_URL), ("常见问题 (FAQ)", FAQ_URL)],
            auto_update_enabled=False,
            on_auto_update_toggled=toggled.append,
            on_check_update=_trigger,
        )
        self.addCleanup(dlg.close)
        assert dlg._auto_update_switch is not None
        assert dlg._check_update_btn is not None
        self.assertFalse(dlg._auto_update_switch.isChecked())
        dlg._auto_update_switch.setChecked(True)
        self.assertEqual(toggled, [True])

        # 点击立即检查：禁用按钮防重复点击，收到新版本回调后展示结果并恢复按钮
        dlg._check_update_btn.click()
        self.assertFalse(dlg._check_update_btn.isEnabled())
        dlg._check_update_btn.click()
        self.assertEqual(len(pending_cb), 1)
        pending_cb.pop()(
            {"update": True, "source": "releases", "current": "3.0.0", "tag": "v3.1.0"}
        )
        QApplication.processEvents()
        self.assertTrue(dlg._check_update_btn.isEnabled())
        self.assertIn("v3.1.0", dlg._update_status_lbl.text())

        # 已是最新版本状态
        dlg._check_update_btn.click()
        pending_cb.pop()({"update": False, "source": "releases", "current": "3.0.0"})
        QApplication.processEvents()
        self.assertIn("已是最新版本", dlg._update_status_lbl.text())

        # 离线状态
        dlg._check_update_btn.click()
        pending_cb.pop()({"update": False, "source": "none"})
        QApplication.processEvents()
        self.assertIn("无法连接", dlg._update_status_lbl.text())

        # 关闭对话框后回调到达不应抛异常
        dlg._check_update_btn.click()
        late_cb = pending_cb.pop()
        dlg.close()
        late_cb({"update": False, "source": "none"})
        QApplication.processEvents()

    def test_viewer_panel_diag_menu_actions_emit_signals(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        fired: list[str] = []
        panel.sig_copy_diag.connect(lambda: fired.append("copy"))
        panel.sig_export_diag.connect(lambda: fired.append("export"))
        panel.sig_open_logs_dir.connect(lambda: fired.append("logs"))

        panel._act_copy_diag.trigger()
        panel._act_export_diag.trigger()
        panel._act_open_logs_dir.trigger()
        self.assertEqual(fired, ["copy", "export", "logs"])

        panel.set_diag_export_busy(True)
        self.assertFalse(panel._act_export_diag.isEnabled())
        panel.set_diag_export_busy(False)
        self.assertTrue(panel._act_export_diag.isEnabled())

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
        )
        panel.set_channels([snap], 0)
        self.assertEqual(panel._stage_stack.currentIndex(), 1)
        panel.set_room(
            "小队",
            [
                RoomMember(
                    id="viewer:2",
                    name="小明",
                    addr="1.2.3.4",
                    sharing=False,
                    watching="local",
                    stale=False,
                )
            ],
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
        with patch.object(
            QAccessible, "updateAccessibility", side_effect=RuntimeError("no AT-SPI")
        ):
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
            self.assertTrue(
                _pump_until(lambda: not dlg._busy and dlg._msg.text().startswith("[成功]"))
            )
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

        # 选中删除 -> 确认后成功播报
        dlg._list.setCurrentRow(0)
        events, ctx = self._capture_events()
        with (
            ctx,  # type: ignore[attr-defined]
            patch(
                "cooppeek.ui.dialogs.confirm_plain_question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
        ):
            dlg._on_delete()
            self.assertTrue(
                _pump_until(lambda: not dlg._busy and dlg._msg.text().startswith("[成功]"))
            )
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
        )
        events, ctx = self._capture_events()
        with ctx:  # type: ignore[attr-defined]
            panel.set_channels([snap], 0)
            first_alerts = [
                e for e in events if e == (panel._badge_status, QAccessible.Event.Alert)
            ]
            # 重复刷新相同错误态不得重复播报
            panel.set_channels([snap], 0)
            second_alerts = [
                e for e in events if e == (panel._badge_status, QAccessible.Event.Alert)
            ]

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


_FORM_CONTROL_TYPES = (
    QLineEdit,
    QSpinBox,
    QDoubleSpinBox,
    QComboBox,
    QSlider,
    QListWidget,
)


def _is_internal_subcontrol(widget: QWidget) -> bool:
    """过滤 Qt 复合控件内部自动生成的子输入框（如 QSpinBox 内的 qt_spinbox_lineedit）。"""
    parent = widget.parentWidget()
    return isinstance(widget, QLineEdit) and isinstance(parent, (QAbstractSpinBox, QComboBox))


def _is_icon_or_monogram_button(btn: QPushButton) -> bool:
    """识别仅显示符号或 2 字符缩写的图标按钮（如 `+`、`?` 或频道轨首字母）。"""
    txt = btn.text().strip()
    if not txt:
        return True
    if txt in {"+", "-", "?", "×", "✕", "…"}:
        return True
    return btn.property("variant") == "rail-icon"


class TestAccessibilityLabeling(unittest.TestCase):
    """WCAG 2.2 SC 4.1.2 / 1.3.1 / 3.3.2 回归守卫：表单控件与图标按钮必须具备无障碍命名。"""

    def _assert_container_accessible(self, root: QWidget) -> tuple[int, int]:
        """遍历容器内所有表单控件与图标按钮，校验 accessibleName 与 QLabel.buddy()。"""
        buddy_labels: dict[QWidget, list[QLabel]] = {}
        for lbl in root.findChildren(QLabel):
            buddy = lbl.buddy()
            if buddy is not None:
                buddy_labels.setdefault(buddy, []).append(lbl)

        form_controls: list[QWidget] = []
        for child in root.findChildren(QWidget):
            if isinstance(child, _FORM_CONTROL_TYPES) and not _is_internal_subcontrol(child):
                form_controls.append(child)

        for ctrl in form_controls:
            acc_name = ctrl.accessibleName().strip()
            self.assertTrue(
                bool(acc_name),
                "表单控件缺少 accessibleName: %r (parent=%r)" % (ctrl, ctrl.parentWidget()),
            )
            labels = buddy_labels.get(ctrl, [])
            self.assertTrue(
                bool(labels),
                "表单控件缺少 QLabel.setBuddy() 关联: %r (accessibleName=%r)" % (ctrl, acc_name),
            )
            self.assertTrue(
                any(bool(lbl.text().strip()) for lbl in labels),
                "表单控件关联的 QLabel 文本为空: %r" % (ctrl,),
            )

        icon_buttons: list[QPushButton] = []
        for btn in root.findChildren(QPushButton):
            if _is_icon_or_monogram_button(btn):
                icon_buttons.append(btn)
                acc_name = btn.accessibleName().strip()
                raw_text = btn.text().strip()
                self.assertTrue(
                    bool(acc_name),
                    "图标/缩写按钮缺少 accessibleName: text=%r" % (raw_text,),
                )
                self.assertNotEqual(
                    acc_name,
                    raw_text,
                    "图标/缩写按钮的 accessibleName 不能直接复用符号或缩写: %r" % (raw_text,),
                )
        return len(form_controls), len(icon_buttons)

    def test_helpers_bind_label_labeled_field_and_icon_button(self) -> None:
        host = QWidget()
        self.addCleanup(host.close)
        edit = QLineEdit(host)
        lbl = bind_accessible_label("测试字段:", edit, description="格式提示", parent=host)
        self.assertIs(lbl.buddy(), edit)
        self.assertEqual(edit.accessibleName(), "测试字段")
        self.assertEqual(edit.accessibleDescription(), "格式提示")

        edit2 = QLineEdit()
        field = LabeledField("房间名", edit2, description="如：小队", parent=host)
        self.assertIs(field.label.buddy(), edit2)
        self.assertEqual(edit2.accessibleName(), "房间名")
        self.assertEqual(edit2.accessibleDescription(), "如：小队")

        btn = IconButton(
            "+", "加入房间 / 添加频道", variant="rail-icon", fixed_size=(38, 38), parent=host
        )
        from cooppeek.ui.widgets import plain_tooltip

        self.assertEqual(btn.text(), "+")
        self.assertEqual(btn.accessibleName(), "加入房间 / 添加频道")
        self.assertEqual(btn.toolTip(), plain_tooltip("加入房间 / 添加频道"))
        with self.assertRaises(ValueError):
            IconButton("+", "   ", parent=host)

    def test_channel_rail_button_accessible_name_tracks_state(self) -> None:
        btn = ChannelRailButton(
            "周末开黑小队", tooltip="周末开黑小队", status="connecting", active=False
        )
        self.addCleanup(btn.close)
        self.assertEqual(btn._btn.text(), "周末")
        initial_name = btn._btn.accessibleName()
        self.assertIn("周末开黑小队", initial_name)
        self.assertIn("正在连接", initial_name)
        self.assertNotIn("当前频道", initial_name)

        btn.set_state("receiving", True, tooltip="周末开黑小队 · 在线")
        active_name = btn._btn.accessibleName()
        self.assertIn("周末开黑小队", active_name)
        self.assertIn("在线接收中", active_name)
        self.assertIn("当前频道", active_name)

        btn.set_state("disconnected", False)
        offline_name = btn._btn.accessibleName()
        self.assertIn("周末开黑小队", offline_name)
        self.assertIn("已断开", offline_name)
        self.assertNotIn("当前频道", offline_name)

    def test_dialogs_all_form_controls_are_labeled(self) -> None:
        login_dlg = LoginDialog("主房", "127.0.0.1:5700")
        self.addCleanup(login_dlg.close)
        n_forms, _ = self._assert_container_accessible(login_dlg)
        self.assertEqual(n_forms, 5)
        self.assertIn("1~32", login_dlg._reg_user.accessibleDescription())

        join_dlg = QuickJoinDialog()
        self.addCleanup(join_dlg.close)
        n_forms, _ = self._assert_container_accessible(join_dlg)
        self.assertEqual(n_forms, 2)
        self.assertIn("CP3:", join_dlg._input.accessibleDescription())
        self.assertTrue(bool(join_dlg._name.accessibleDescription()))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        acc_dlg = AccountsDialog(store)
        self.addCleanup(acc_dlg.close)
        n_forms, _ = self._assert_container_accessible(acc_dlg)
        self.assertEqual(n_forms, 3)
        self.assertEqual(acc_dlg._list.accessibleName(), "已授权观看账号")
        self.assertEqual(acc_dlg._user_in.accessibleName(), "用户名")
        self.assertEqual(acc_dlg._pwd_in.accessibleName(), "密码")

    def test_host_console_all_form_controls_are_labeled(self) -> None:
        win = HostConsoleWindow(runtime=None, monitors=["0: 全部屏幕 (1920x1080)"])
        self.addCleanup(win.close)
        n_forms, _ = self._assert_container_accessible(win)
        self.assertEqual(n_forms, 25)
        self.assertEqual(win._res_combo.accessibleName(), "输出分辨率")
        self.assertEqual(win._room_name_in.accessibleName(), "房间名")
        self.assertEqual(win._overview_fp_in.accessibleName(), "证书指纹")
        self.assertEqual(win._auth_fp_in.accessibleName(), "SHA-256 证书指纹")
        self.assertEqual(win._capture_mode_combo.accessibleName(), "采集模式")
        self.assertEqual(win._win_combo.accessibleName(), "目标窗口")
        self.assertEqual(win._public_addr_in.accessibleName(), "公网或局域网地址")
        self.assertTrue(bool(win._frp_public_addr_in.accessibleName()))
        self.assertEqual(win._conn_mode_combo.accessibleName(), "连接模式")
        self.assertEqual(win._lan_ip_combo.accessibleName(), "局域网候选地址")
        self.assertIn("像素", win._reg_x.accessibleName())
        self.assertEqual(win._log_view.accessibleName(), "实时日志")

    def test_viewer_panel_sliders_and_rail_buttons_are_accessible(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        snap = ChannelSnapshot(
            name="周末开黑",
            addr="frp.example.com:20001",
            status="receiving",
            auth_msg="",
            fps=60.0,
            latency_ms=15.0,
            latency_p50=14.0,
            latency_p95=20.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="周末开黑小队",
        )
        panel.set_channels([snap], 0)
        n_forms, n_icons = self._assert_container_accessible(panel)
        self.assertEqual(n_forms, 12)
        self.assertEqual(n_icons, 3)
        self.assertEqual(panel._width_slider.accessibleName(), "显示宽度")
        self.assertEqual(panel._alpha_slider.accessibleName(), "不透明度")
        self.assertEqual(panel._volume_slider.accessibleName(), "伴音音量")
        self.assertEqual(panel._hotkey_inputs["toggle_overlay"].accessibleName(), "显隐悬浮窗")
        self.assertEqual(
            panel._hotkey_inputs["toggle_stage_fullscreen"].accessibleName(),
            "独立舞台全屏",
        )
        self.assertEqual(panel._hotkey_inputs["toggle_share"].accessibleName(), "启停屏幕共享")

        icon_names = {
            btn.text().strip(): btn.accessibleName()
            for btn in panel.findChildren(QPushButton)
            if _is_icon_or_monogram_button(btn)
        }
        self.assertEqual(icon_names["+"], "加入房间 / 添加频道")
        self.assertEqual(icon_names["?"], "关于 CoopPeek")
        self.assertIn("周末开黑", icon_names["周末"])
        self.assertIn("在线接收中", icon_names["周末"])

    def test_accessibility_audit_fails_on_unlabeled_control(self) -> None:
        """反向验证：一旦新增未标注控件，无障碍测试必须失败而非静默放行。"""
        container = QWidget()
        self.addCleanup(container.close)
        QLineEdit(container)
        with self.assertRaises(AssertionError):
            self._assert_container_accessible(container)


class TestFocusRingRendering(unittest.TestCase):
    """焦点环绘制、内联样式清理与自定义控件键盘聚焦回归测试。"""

    @staticmethod
    def _count_ring_pixels(
        img: object,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        target: QColor,
        tol: int = 36,
    ) -> int:
        from PySide6.QtGui import QImage

        assert isinstance(img, QImage)
        hits = 0
        for y in range(max(0, y0), min(img.height(), y1)):
            for x in range(max(0, x0), min(img.width(), x1)):
                c = img.pixelColor(x, y)
                if (
                    abs(c.red() - target.red()) <= tol
                    and abs(c.green() - target.green()) <= tol
                    and abs(c.blue() - target.blue()) <= tol
                ):
                    hits += 1
        return hits

    def test_toggle_switch_paints_unclipped_focus_ring_when_focused(self) -> None:
        ring_color = QColor(T.FOCUS_RING_COLOR)
        for checked in (False, True):
            with self.subTest(checked=checked):
                host = QWidget()
                host.setStyleSheet(f"background-color: {T.BG_RAISED};")
                self.addCleanup(host.close)

                toggle = ToggleSwitch("测试开关", host)
                toggle.setChecked(checked)
                hint = toggle.sizeHint()
                toggle.resize(hint)
                toggle.move(10, 10)
                other = QPushButton("其他", host)
                other.move(10, hint.height() + 20)
                host.resize(max(hint.width(), 120) + 20, hint.height() + 60)
                host.show()
                host.activateWindow()
                other.setFocus(Qt.FocusReason.TabFocusReason)
                QApplication.processEvents()
                self.assertFalse(toggle.hasFocus())

                # 未聚焦时外缘焦点环区域不应出现焦点环色值
                unfocused_img = toggle.grab().toImage()
                pad = T.FOCUS_RING_WIDTH + T.FOCUS_RING_OFFSET
                tw = ToggleSwitch._TRACK_W
                th = ToggleSwitch._TRACK_H
                ty = (toggle.height() - th) // 2
                top_unfocused = self._count_ring_pixels(
                    unfocused_img, pad, max(0, ty - pad), pad + tw, ty, ring_color
                )
                self.assertEqual(top_unfocused, 0)

                # 聚焦后轨道四周（上、下、左、右）均应绘制完整且未裁剪的焦点环
                host.activateWindow()
                toggle.setFocus(Qt.FocusReason.TabFocusReason)
                QApplication.processEvents()
                self.assertTrue(toggle.hasFocus())

                focused_img = toggle.grab().toImage()
                top_hits = self._count_ring_pixels(
                    focused_img, pad, max(0, ty - pad), pad + tw, ty, ring_color
                )
                bottom_hits = self._count_ring_pixels(
                    focused_img,
                    pad,
                    ty + th,
                    pad + tw,
                    min(toggle.height(), ty + th + pad),
                    ring_color,
                )
                left_hits = self._count_ring_pixels(focused_img, 0, ty, pad, ty + th, ring_color)
                right_hits = self._count_ring_pixels(
                    focused_img, pad + tw, ty, pad + tw + pad, ty + th, ring_color
                )
                self.assertGreater(top_hits, 0, "ToggleSwitch 顶部缺少焦点环像素")
                self.assertGreater(bottom_hits, 0, "ToggleSwitch 底部缺少焦点环像素")
                self.assertGreater(left_hits, 0, "ToggleSwitch 左侧缺少焦点环像素")
                self.assertGreater(right_hits, 0, "ToggleSwitch 右侧缺少焦点环像素")

    def test_member_row_and_overlay_quick_buttons_use_named_variants(self) -> None:
        mrow = MemberRow(
            "m1", "小明", "online", "正在共享", action_text="观看", on_action=lambda _mid: None
        )
        self.addCleanup(mrow.close)
        btns = mrow.findChildren(QPushButton)
        self.assertEqual(len(btns), 1)
        self.assertEqual(btns[0].property("variant"), "row-action")
        self.assertEqual(btns[0].styleSheet(), "")

        ov = OverlayWindow(
            "测试",
            on_toggle_panel=lambda: None,
            on_next_source=lambda: None,
            on_toggle_click_through=lambda: None,
        )
        self.addCleanup(ov.close)
        qbtns = ov._quick_box.findChildren(QPushButton)
        self.assertEqual(len(qbtns), 3)
        for btn in qbtns:
            self.assertEqual(btn.property("variant"), "overlay-quick")
            self.assertEqual(btn.styleSheet(), "")

    def test_source_row_has_strong_focus_policy_and_row_role(self) -> None:
        row = SourceRow("local", "房主画面", "1080p", active=False, live=True)
        self.addCleanup(row.close)
        self.assertEqual(row.focusPolicy(), Qt.FocusPolicy.StrongFocus)
        self.assertEqual(row.property("role"), "row")

    def test_compact_controls_meet_24px_minimum_target_size(self) -> None:
        qss = build_qss()

        mrow = MemberRow(
            "m1", "小明", "online", "正在共享", action_text="观看", on_action=lambda _mid: None
        )
        mrow.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        mrow.setStyleSheet(qss)
        self.addCleanup(mrow.close)
        mrow.show()
        QApplication.processEvents()
        action_btn = mrow.findChildren(QPushButton)[0]
        self.assertGreaterEqual(action_btn.minimumWidth(), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(action_btn.minimumHeight(), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(action_btn.width(), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(action_btn.height(), T.MIN_TARGET_SIZE)

        # 无标签 ToggleSwitch 也必须维持 >= 42x26（且 >= 24x24）
        toggle = ToggleSwitch("")
        toggle.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        toggle.setStyleSheet(qss)
        self.addCleanup(toggle.close)
        toggle.show()
        QApplication.processEvents()
        self.assertGreaterEqual(toggle.minimumWidth(), 42)
        self.assertGreaterEqual(toggle.minimumHeight(), max(26, T.MIN_TARGET_SIZE))
        self.assertGreaterEqual(toggle.width(), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(toggle.height(), T.MIN_TARGET_SIZE)

        chk = QCheckBox("启用选项")
        chk.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        chk.setStyleSheet(qss)
        self.addCleanup(chk.close)
        chk.show()
        QApplication.processEvents()
        self.assertGreaterEqual(chk.height(), T.MIN_TARGET_SIZE)

        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        slider.setStyleSheet(qss)
        self.addCleanup(slider.close)
        slider.show()
        QApplication.processEvents()
        self.assertGreaterEqual(slider.height(), T.MIN_TARGET_SIZE)


class TestVideoCanvasSharingAndPainting(unittest.TestCase):
    def test_set_image_shares_reference_and_rejects_null(self) -> None:
        canvas = VideoCanvas(placeholder="无画面", keep_aspect=True)
        self.addCleanup(canvas.close)
        self.assertFalse(canvas.set_image(QImage()))
        self.assertFalse(canvas.has_frame)
        self.assertIsNone(canvas.current_image())

        img = QImage(32, 24, QImage.Format.Format_BGR888)
        img.fill(QColor(12, 34, 56))
        self.assertTrue(canvas.set_image(img))
        self.assertTrue(canvas.has_frame)
        self.assertIs(canvas.current_image(), img)
        self.assertEqual(canvas._img_shape, (32, 24))

        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.set_preview_image(img)
        self.assertTrue(panel.preview_canvas.has_frame)
        self.assertIs(panel.preview_canvas.current_image(), img)

        panel.set_preview_image(None, placeholder="等待连接")
        self.assertFalse(panel.preview_canvas.has_frame)
        self.assertIsNone(panel.preview_canvas.current_image())
        self.assertEqual(panel.preview_canvas._placeholder, "等待连接")

    def test_paint_event_skips_fill_rect_for_opaque_full_rect_frame(self) -> None:
        counts = {"fill": 0, "draw": 0}

        class _SpyPainter(QPainter):
            def fillRect(self, *args: object, **kwargs: object) -> None:  # type: ignore[override]
                counts["fill"] += 1
                super().fillRect(*args, **kwargs)  # type: ignore[call-overload]

            def drawImage(self, *args: object, **kwargs: object) -> None:  # type: ignore[override]
                counts["draw"] += 1
                super().drawImage(*args, **kwargs)  # type: ignore[call-overload]

        img = QImage(64, 36, QImage.Format.Format_BGR888)
        img.fill(QColor(20, 120, 220))

        # 1. keep_aspect=False 且有有效帧：跳过 fillRect，直接全区域 drawImage
        opaque_canvas = VideoCanvas(placeholder="占位", keep_aspect=False, rounded=False)
        opaque_canvas.resize(160, 90)
        self.addCleanup(opaque_canvas.close)
        opaque_canvas.set_image(img)
        with patch("cooppeek.ui.widgets.QPainter", _SpyPainter):
            opaque_canvas.grab()
        self.assertEqual(counts["fill"], 0)
        self.assertGreaterEqual(counts["draw"], 1)

        # 2. keep_aspect=True 且有有效帧：保留背景 fillRect（信箱黑边）
        counts["fill"] = 0
        counts["draw"] = 0
        aspect_canvas = VideoCanvas(placeholder="占位", keep_aspect=True, rounded=True)
        aspect_canvas.resize(160, 90)
        self.addCleanup(aspect_canvas.close)
        aspect_canvas.set_image(img)
        with patch("cooppeek.ui.widgets.QPainter", _SpyPainter):
            aspect_canvas.grab()
        self.assertGreaterEqual(counts["fill"], 1)
        self.assertGreaterEqual(counts["draw"], 1)

        # 3. 无帧占位态：必须调用 fillRect 清底
        counts["fill"] = 0
        counts["draw"] = 0
        opaque_canvas.set_placeholder("已断开")
        with patch("cooppeek.ui.widgets.QPainter", _SpyPainter):
            opaque_canvas.grab()
        self.assertGreaterEqual(counts["fill"], 1)
        self.assertEqual(counts["draw"], 0)

    def test_quick_join_sanitizes_cp3_validates_manual_addr_and_checks_duplicates(self) -> None:
        dlg = QuickJoinDialog(existing_addrs=["127.0.0.1:5700"])
        dlg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(dlg.close)
        dlg.show()
        QApplication.processEvents()

        # 1. 非法手工地址：留在弹窗内、保留输入文本、内联报错并聚焦回输入框
        dlg._input.setText("bad-host:99999")
        dlg._on_submit()
        self.assertIsNone(dlg.result_channel)
        self.assertEqual(dlg._input.text(), "bad-host:99999")
        self.assertTrue(dlg._err.isVisible())
        self.assertIn("无效", dlg._err.text())
        self.assertIs(dlg.focusWidget(), dlg._input)

        # 2. 重复地址：留在弹窗内、保留输入文本、内联报错并聚焦回输入框
        dlg._input.setText(" 127.0.0.1:5700 ")
        dlg._on_submit()
        self.assertIsNone(dlg.result_channel)
        self.assertEqual(dlg._input.text(), " 127.0.0.1:5700 ")
        self.assertTrue(dlg._err.isVisible())
        self.assertIn("已存在", dlg._err.text())
        self.assertIs(dlg.focusWidget(), dlg._input)

        # 3. 含零宽前缀且小写 cp3: 邀请码：正常预览并解析提交
        code = make_invite("frp.example.com:20001", room_name="黑神话")
        pasted = "\u200b\ufeffcp3:" + code[4:] + "\u3000"
        dlg._input.setText(pasted)
        self.assertTrue(dlg._preview.isVisible())
        self.assertIn("frp.example.com:20001", dlg._preview.text())
        self.assertEqual(dlg._name.text(), "黑神话")
        dlg._on_submit()
        self.assertEqual(dlg.result_channel, ("黑神话", "frp.example.com:20001"))

    def test_accounts_dialog_delete_cancel_keeps_account_intact(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        store.register("alice", "secret123")
        dlg = AccountsDialog(store)
        self.addCleanup(dlg.close)
        dlg._list.setCurrentRow(0)
        with patch(
            "cooppeek.ui.dialogs.confirm_plain_question",
            return_value=QMessageBox.StandardButton.No,
        ) as mock_q:
            dlg._on_delete()
        mock_q.assert_called_once()
        self.assertIn("alice", mock_q.call_args.args[2])
        self.assertEqual(store.count(), 1)

    def test_viewer_panel_set_room_connected_controls_host_source_liveness(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.set_room("小队", [], "local", connected=False)
        host_row = panel._source_rows["local"]
        self.assertFalse(host_row._live)
        self.assertEqual(host_row._dot._state, "offline")

        panel.set_room("小队", [], "local", connected=True)
        self.assertIs(panel._source_rows["local"], host_row)
        self.assertTrue(host_row._live)
        self.assertEqual(host_row._dot._state, "online")

    def test_viewer_app_localized_status_member_names_and_remove_confirmation(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [
            {"name": "主房", "addr": "127.0.0.1:5701"},
            {"name": "二房", "addr": "127.0.0.1:5702"},
        ]
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        vapp.panel.show()
        QApplication.processEvents()

        ch0 = vapp.controller.channels[0]
        ch1 = vapp.controller.channels[1]
        ch0.status = "disconnected"
        ch1.status = "connecting"
        vapp._refresh_all_views()

        # 悬浮窗与频道轨提示均应显示中文状态，无英文枚举
        self.assertIn("已断开", vapp.overlay.status_label.text())
        self.assertNotIn("disconnected", vapp.overlay.status_label.text())
        self.assertIn("已断开", vapp.panel._rail_buttons[0].toolTip())
        self.assertNotIn("disconnected", vapp.panel._rail_buttons[0].toolTip())
        self.assertIn("正在连接", vapp.panel._rail_buttons[1].toolTip())
        self.assertNotIn("connecting", vapp.panel._rail_buttons[1].toolTip())
        self.assertFalse(vapp.panel._source_rows["local"]._live)

        # 在线接收并观看队友时：悬浮窗 HUD 与状态栏应显示成员昵称而非 peer:2
        ch0.status = "receiving"
        ch0.fps = 60.0
        ch0.room_state = RoomState(
            room_name="开黑小队",
            self_id="peer:self",
            members=[
                RoomMember(
                    id="peer:2",
                    name="小明",
                    addr="10.0.0.2",
                    sharing=True,
                    watching="local",
                    stale=False,
                ),
            ],
        )
        ch0.watch_source = "peer:2"
        vapp._refresh_all_views()
        self.assertIn("小明", vapp.overlay.status_label.text())
        self.assertNotIn("peer:2", vapp.overlay.status_label.text())
        self.assertTrue(vapp.panel._source_rows["local"]._live)

        # 取消移除频道确认框：保留频道不动
        with patch(
            "cooppeek.ui.viewer_app.confirm_plain_question",
            return_value=QMessageBox.StandardButton.No,
        ) as mock_q:
            vapp._on_remove_channel(0)
        mock_q.assert_called_once()
        self.assertIn("主房", mock_q.call_args.args[2])
        self.assertEqual(len(vapp.controller.channels), 2)

        # 确认移除频道：正常摘除
        with (
            patch(
                "cooppeek.ui.viewer_app.confirm_plain_question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
            patch.object(vapp.controller, "save_channels"),
        ):
            vapp._on_remove_channel(0)
        self.assertEqual(len(vapp.controller.channels), 1)
        self.assertEqual(vapp.controller.channels[0].name, "二房")

    def test_theme_scoped_rules_and_pressed_states(self) -> None:
        qss = build_qss()
        self.assertIn('QFrame[role="log-drawer"]', qss)
        self.assertIn("QWidget#splash-window", qss)
        self.assertIn('QPushButton[variant="ghost"]:pressed', qss)
        self.assertIn('QPushButton[variant="row-action"]:pressed', qss)
        self.assertIn('QPushButton[variant="overlay-quick"]:pressed', qss)

    def test_about_dialog_renders_all_hotkey_specs(self) -> None:
        dlg = AboutDialog(version="3.0.0", links=[("GitHub 发布页", RELEASES_URL)])
        self.addCleanup(dlg.close)
        texts = [lbl.text() for lbl in dlg.findChildren(QLabel)]
        joined = "\n".join(texts)
        self.assertIn("全局快捷键", joined)
        for _hk_id, _mods, _vk, label, action in HOTKEY_SPECS:
            self.assertIn(label, texts)
            desc = HOTKEY_ACTION_LABELS.get(action, action)
            self.assertIn(desc, texts)

    def test_share_invite_toast_top_right_placement(self) -> None:
        toast = ShareInviteToast(
            "队友A",
            "开黑房",
            lambda: None,
            lambda: None,
        )
        self.addCleanup(toast.close)
        toast.show_corner(top_offset=16)
        QApplication.processEvents()
        self.assertTrue(toast.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        screen = QApplication.primaryScreen()
        assert screen is not None
        geo = screen.availableGeometry()
        self.assertEqual(toast.y(), geo.top() + 16)
        self.assertLessEqual(toast.x() + toast.width(), geo.right() + 1)

    def test_version_badge_normalization_panel_and_viewer_app(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        for raw in ("v3.1.0", "V3.1.0", "3.1.0"):
            panel.set_update_available(raw)
            self.assertEqual(panel._update_btn.text(), "新版本 v3.1.0")
        panel.set_update_available("新版本")
        self.assertEqual(panel._update_btn.text(), "新版本")

        vapp = ViewerApp(
            copy.deepcopy(DEFAULT_CONFIG),
            auto_start_channels=False,
            enable_hotkeys=False,
        )
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)
        vapp._on_update_msg(f"有新版 v3.2.0 可下载（GitHub Releases） - {RELEASES_URL}")
        self.assertEqual(vapp.panel._update_btn.text(), "新版本 v3.2.0")

    def test_host_console_scoped_log_drawer_and_update_controls(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        runtime = HostRuntime(cfg, accounts=None)
        win = HostConsoleWindow(runtime, monitors=["0: 全部屏幕 (1920x1080)"])
        self.addCleanup(win.close)

        # 日志抽屉采用 role="log-drawer"，无未限定内联样式表
        log_drawer = win._log_view.parentWidget()
        self.assertIsNotNone(log_drawer)
        assert log_drawer is not None
        self.assertEqual(log_drawer.property("role"), "log-drawer")
        self.assertEqual(log_drawer.styleSheet(), "")

        # 更新检查开关默认关闭，切换后持久化到 config["update_check"]["enabled"]
        self.assertFalse(win._update_en_chk.isChecked())
        self.assertFalse(runtime.cfg["update_check"]["enabled"])
        with patch("cooppeek.ui.host_console.save_config") as mock_save:
            win._update_en_chk.setChecked(True)
            QApplication.processEvents()
        self.assertTrue(runtime.cfg["update_check"]["enabled"])
        mock_save.assert_called()

        # 手动检查更新：发现新版本时标准化为 "新版本 v3.2.0"
        rel = {"update": True, "tag": "v3.2.0", "url": RELEASES_URL, "source": "releases"}
        with patch("cooppeek.ui.host_console.check_release", return_value=rel):
            win._on_manual_update_check()
            self.assertTrue(_pump_until(lambda: win._check_update_btn.isEnabled()))
        self.assertEqual(win._update_btn.text(), "新版本 v3.2.0")
        self.assertTrue(win._update_btn.isVisibleTo(win))

        # 手动检查更新：无更新时状态栏提示已是最新
        no_rel = {"update": False, "source": "releases"}
        with patch("cooppeek.ui.host_console.check_release", return_value=no_rel):
            win._on_manual_update_check()
            self.assertTrue(_pump_until(lambda: win._check_update_btn.isEnabled()))
        self.assertIn("最新", win._status_lbl.text())


class TestFocusGuardAndDialogFocusOrder(unittest.TestCase):
    """共享 FocusGuard 与 AccountsDialog / AboutDialog WCAG 2.2 SC 2.4.3 焦点保护回归测试。"""

    def test_focus_guard_relocates_only_when_focus_within_and_respects_fallbacks(self) -> None:
        from PySide6.QtWidgets import QFrame, QVBoxLayout

        from cooppeek.ui.widgets import FocusGuard

        root = QWidget()
        self.addCleanup(root.close)
        lay = QVBoxLayout(root)
        banner = QFrame(root)
        b_lay = QVBoxLayout(banner)
        inner_btn = QPushButton("横幅动作", banner)
        b_lay.addWidget(inner_btn)
        sibling_btn = QPushButton("相邻按钮", root)
        default_btn = QPushButton("默认兜底", root)
        lay.addWidget(banner)
        lay.addWidget(sibling_btn)
        lay.addWidget(default_btn)
        root.show()
        root.activateWindow()

        guard = FocusGuard(root, default_fallbacks=lambda: [default_btn])

        # 焦点在外部控件时，隐藏或禁用横幅绝不抢占焦点
        default_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(root.focusWidget(), default_btn)
        guard.safe_set_visible(banner, False, (sibling_btn,))
        self.assertTrue(banner.isHidden())
        self.assertIs(root.focusWidget(), default_btn)

        # 焦点在横幅子按钮上时，隐藏横幅应迁移焦点至逻辑相邻按钮
        banner.setVisible(True)
        inner_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(root.focusWidget(), inner_btn)
        guard.safe_set_visible(banner, False, (sibling_btn,))
        QApplication.processEvents()
        self.assertTrue(banner.isHidden())
        self.assertIs(root.focusWidget(), sibling_btn)

        # 禁用相邻按钮时，焦点应自动回落至默认兜底按钮
        guard.safe_set_enabled(sibling_btn, False)
        QApplication.processEvents()
        self.assertFalse(sibling_btn.isEnabled())
        self.assertIs(root.focusWidget(), default_btn)

    def test_accounts_dialog_busy_and_delete_preserve_focus_and_restore_selection(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        store.register("alice", "pass1234")
        store.register("bob", "pass1234")

        dlg = AccountsDialog(store)
        self.addCleanup(dlg.close)
        dlg.show()
        dlg.activateWindow()
        QApplication.processEvents()
        self.assertEqual(dlg._list.count(), 2)

        # 1) _set_busy(True) 禁用 _add_btn 前必须迁移焦点，不得留在禁用控件上
        dlg._add_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(dlg.focusWidget(), dlg._add_btn)
        dlg._set_busy(True)
        QApplication.processEvents()
        self.assertFalse(dlg._add_btn.isEnabled())
        focused = dlg.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.isEnabled())
        self.assertIsNot(focused, dlg._add_btn)
        dlg._set_busy(False)

        # 2) 删除首行账号（剩余 1 个账号）：busy 期间安全迁移焦点，完成后选中下一行并聚焦列表
        dlg._list.setCurrentRow(0)
        dlg._del_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(dlg.focusWidget(), dlg._del_btn)

        with patch(
            "cooppeek.ui.dialogs.confirm_plain_question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            dlg._on_delete()
            QApplication.processEvents()
            focused_during_busy = dlg.focusWidget()
            self.assertIsNotNone(focused_during_busy)
            assert focused_during_busy is not None
            self.assertTrue(focused_during_busy.isEnabled())
            self.assertTrue(_pump_until(lambda: not dlg._busy))

        self.assertEqual(dlg._list.count(), 1)
        self.assertEqual(dlg._list.currentRow(), 0)
        self.assertIs(dlg.focusWidget(), dlg._list)

        # 3) 删除最后一个账号：列表变空后焦点回落至用户名输入框 _user_in
        dlg._del_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        with patch(
            "cooppeek.ui.dialogs.confirm_plain_question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            dlg._on_delete()
            self.assertTrue(_pump_until(lambda: not dlg._busy))

        self.assertEqual(dlg._list.count(), 0)
        self.assertIs(dlg.focusWidget(), dlg._user_in)

    def test_about_dialog_check_update_relocates_focus_before_disabling(self) -> None:
        from cooppeek.ui.dialogs import AboutDialog

        dlg = AboutDialog(
            "3.0.0",
            auto_update_enabled=False,
            on_check_update=lambda _cb: True,
        )
        self.addCleanup(dlg.close)
        dlg.show()
        dlg.activateWindow()
        QApplication.processEvents()
        assert dlg._check_update_btn is not None
        dlg._check_update_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(dlg.focusWidget(), dlg._check_update_btn)

        dlg._on_check_update_clicked()
        QApplication.processEvents()
        self.assertFalse(dlg._check_update_btn.isEnabled())
        focused = dlg.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.isEnabled())
        self.assertIsNot(focused, dlg._check_update_btn)


if __name__ == "__main__":
    unittest.main()
