# -*- coding: utf-8 -*-
"""对话框、共享邀请非抢焦点条、观看端面板与共享端控制台基础交互测试。"""

import copy
import os
import tempfile
import unittest

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QSlider,
    QSpinBox,
    QWidget,
)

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
    ChannelRailButton,
    IconButton,
    LabeledField,
    bind_accessible_label,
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

        btn = IconButton("+", "加入房间 / 添加频道", variant="rail-icon", fixed_size=(38, 38), parent=host)
        self.assertEqual(btn.text(), "+")
        self.assertEqual(btn.accessibleName(), "加入房间 / 添加频道")
        self.assertEqual(btn.toolTip(), "加入房间 / 添加频道")
        with self.assertRaises(ValueError):
            IconButton("+", "   ", parent=host)

    def test_channel_rail_button_accessible_name_tracks_state(self) -> None:
        btn = ChannelRailButton("周末开黑小队", tooltip="周末开黑小队", status="connecting", active=False)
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
        self.assertEqual(n_forms, 16)
        self.assertEqual(win._room_name_in.accessibleName(), "房间名")
        self.assertEqual(win._public_addr_in.accessibleName(), "公网或局域网地址")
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
            member_count=2,
        )
        panel.set_channels([snap], 0)
        n_forms, n_icons = self._assert_container_accessible(panel)
        self.assertEqual(n_forms, 2)
        self.assertEqual(n_icons, 3)
        self.assertEqual(panel._width_slider.accessibleName(), "显示宽度")
        self.assertEqual(panel._alpha_slider.accessibleName(), "不透明度")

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


if __name__ == "__main__":
    unittest.main()
