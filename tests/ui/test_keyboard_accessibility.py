# -*- coding: utf-8 -*-
"""键盘无障碍、原生 Qt 语义控件、邀请横幅镜像与无热键面板兜底测试。"""

import copy
import time
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QAccessible
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.messages import RoomMember, RoomState
from cooppeek.ui import tokens as T
from cooppeek.ui.overlay import NUDGE_STEP, OverlayWindow
from cooppeek.ui.theme import apply_theme, build_qss
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import SourceRow
from cooppeek.viewer.channel import ChannelSnapshot


def setUpModule() -> None:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    apply_theme(app)


def _sample_snapshot(watch_source: str = "local") -> ChannelSnapshot:
    return ChannelSnapshot(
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
        watch_source=watch_source,
        sharing=False,
        backlog_ms=0.0,
        drop_pct=0.0,
        room_name="小队",
        member_count=2,
    )


class TestKeyboardAccessibility(unittest.TestCase):
    def test_source_row_native_button_accessibility_and_key_activation(self) -> None:
        row = SourceRow("peer:2", "小明", "实时共享中", active=False, live=True)
        row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(row.close)

        self.assertIsInstance(row, QAbstractButton)
        self.assertTrue(row.isCheckable())
        self.assertFalse(row.isChecked())
        self.assertEqual(row.focusPolicy(), Qt.FocusPolicy.StrongFocus)

        row.show()
        row.setFocus()
        QApplication.processEvents()

        iface = QAccessible.queryAccessibleInterface(row)
        self.assertIsNotNone(iface)
        assert iface is not None
        self.assertIn(iface.role(), (QAccessible.Role.Button, QAccessible.Role.CheckBox))
        self.assertEqual(iface.text(QAccessible.Text.Name), "小明")
        self.assertTrue(bool(iface.state().checkable))
        self.assertFalse(bool(iface.state().checked))

        selected_ids: list[str] = []
        row.selected.connect(selected_ids.append)

        # Space 键原生激活
        QTest.keyClick(row, Qt.Key.Key_Space)
        self.assertEqual(selected_ids, ["peer:2"])
        self.assertTrue(row.isChecked())
        self.assertTrue(bool(iface.state().checked))

        # Enter/Return 键同样可激活
        QTest.keyClick(row, Qt.Key.Key_Return)
        self.assertEqual(selected_ids, ["peer:2", "peer:2"])
        self.assertTrue(row.isChecked())

    def test_viewer_panel_tab_visits_source_rows_and_switches_source(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        panel.set_channels([_sample_snapshot()], 0)
        panel.set_room(
            "小队",
            [
                RoomMember(
                    id="peer:2",
                    name="小明",
                    addr="10.0.0.2",
                    sharing=True,
                    watching="local",
                    stale=False,
                ),
                RoomMember(
                    id="peer:3",
                    name="小红",
                    addr="10.0.0.3",
                    sharing=True,
                    watching="local",
                    stale=False,
                ),
            ],
            "local",
        )
        panel.show()
        QApplication.processEvents()

        rows = panel.findChildren(SourceRow)
        self.assertEqual([r.source_id for r in rows], ["local", "peer:2", "peer:3"])
        self.assertTrue(rows[0].isChecked())
        self.assertFalse(rows[1].isChecked())

        picked: list[str] = []
        panel.sig_select_source.connect(picked.append)

        # 从第一个 SourceRow 开始 Tab 遍历，确认焦点能顺序到达后续 SourceRow 并响应 Enter
        rows[0].setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), rows[0])

        QTest.keyClick(rows[0], Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), rows[1])

        QTest.keyClick(rows[1], Qt.Key.Key_Return)
        self.assertEqual(picked, ["peer:2"])

    def test_theme_defines_focus_ring_with_border_focus_token(self) -> None:
        qss = build_qss()
        self.assertIn('QAbstractButton[role="row"]:focus', qss)
        self.assertIn("QPushButton:focus", qss)
        self.assertIn(T.BORDER_FOCUS, qss)

    def test_share_invite_mirrored_in_panel_banner_keyboard_accept_and_escape(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = []
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        vapp.panel.show()
        QApplication.processEvents()

        fake_ch = MagicMock()
        fake_ch.name = "开黑房"

        # 1. 收到邀请：悬浮 Toast 不抢焦点，且控制台横幅可见，键盘 Enter 接受
        with patch("cooppeek.ui.dialogs.ShareInviteToast.show_corner", return_value=None):
            vapp._show_share_invite(fake_ch, "小明")

        self.assertEqual(len(vapp._invite_toasts), 1)
        toast = vapp._invite_toasts[0]
        self.assertTrue(toast.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertTrue(bool(toast.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))
        self.assertTrue(vapp.panel.invite_banner.isVisible())

        vapp.panel.invite_banner.accept_btn.setFocus()
        QApplication.processEvents()
        QTest.keyClick(vapp.panel.invite_banner.accept_btn, Qt.Key.Key_Return)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if fake_ch.set_share.call_count >= 1 and "share_toggle" not in vapp._in_flight_actions:
                break
            time.sleep(0.005)

        fake_ch.set_share.assert_called_once_with(True)
        self.assertFalse(vapp.panel.invite_banner.isVisible())
        self.assertEqual(len(vapp._invite_toasts), 0)

        # 2. 第二次邀请：在横幅内按 Escape 婉拒，不得开启共享
        fake_ch.reset_mock()
        with patch("cooppeek.ui.dialogs.ShareInviteToast.show_corner", return_value=None):
            vapp._show_share_invite(fake_ch, "小红")

        self.assertTrue(vapp.panel.invite_banner.isVisible())
        vapp.panel.invite_banner.accept_btn.setFocus()
        QApplication.processEvents()
        QTest.keyClick(vapp.panel.invite_banner.accept_btn, Qt.Key.Key_Escape)
        QApplication.processEvents()

        fake_ch.set_share.assert_not_called()
        self.assertFalse(vapp.panel.invite_banner.isVisible())
        self.assertEqual(len(vapp._invite_toasts), 0)

    def test_share_invite_toasts_deduplicated_capped_and_pruned_on_close(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = []
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        channels = []
        for idx in range(5):
            ch = MagicMock()
            ch.name = "频道%d" % idx
            channels.append(ch)

        with patch("cooppeek.ui.dialogs.ShareInviteToast.show_corner", return_value=None):
            # 1) 同一频道连续邀请应替换旧 Toast，不重复堆积
            vapp._show_share_invite(channels[0], "队友A")
            first_toast = vapp._invite_toasts[0]
            self.assertTrue(first_toast.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose))
            vapp._show_share_invite(channels[0], "队友B")
            self.assertEqual(len(vapp._invite_toasts), 1)
            self.assertIsNot(vapp._invite_toasts[0], first_toast)
            self.assertEqual(vapp.panel.invite_banner.pending_count(), 1)

            # 2) 多频道并发邀请时并发 Toast 上限为 3
            for idx in range(1, 5):
                vapp._show_share_invite(channels[idx], "队友%d" % idx)
            self.assertEqual(len(vapp._invite_toasts), 3)
            self.assertEqual(vapp.panel.invite_banner.pending_count(), 3)

            # 3) 通过系统关闭/快速关闭 Toast 时立即清理且重复关闭不抛 ValueError
            active_toasts = list(vapp._invite_toasts)
            for toast in active_toasts:
                toast.close()
                toast.close()
            QApplication.processEvents()
            self.assertEqual(len(vapp._invite_toasts), 0)
            self.assertEqual(vapp.panel.invite_banner.pending_count(), 0)

    def test_overlay_nudge_position_clamps_and_locks_until_reset(self) -> None:
        ov = OverlayWindow("微调测试")
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        fake_geo = QRect(0, 0, 1280, 720)
        with patch.object(ov, "_screen_geometry", return_value=fake_geo):
            ov.resize(480, 296)
            ov.move(QPoint(300, 200))
            pos = ov.nudge_position(-NUDGE_STEP, NUDGE_STEP)
            self.assertEqual(pos, QPoint(300 - NUDGE_STEP, 200 + NUDGE_STEP))
            self.assertEqual(ov.pos(), pos)
            self.assertTrue(ov._user_moved)

            # 越界微调会被夹紧到屏幕内
            clamped = ov.nudge_position(-5000, -5000)
            self.assertEqual(clamped, QPoint(0, 0))

            ov.reset_position()
            self.assertFalse(ov._user_moved)

    def test_panel_overlay_actions_and_nudging_work_without_hotkeys(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5700"}]
        cfg["viewer"]["click_through"] = False
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        # 确认 OverlayWindow 仍保持非抢焦点属性
        self.assertTrue(vapp.overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertTrue(bool(vapp.overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))

        active = vapp.controller.active_channel
        self.assertIsNotNone(active)
        assert active is not None
        active.room_state = RoomState(
            room_name="小队",
            self_id="viewer:self",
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
        vapp._refresh_all_views()
        vapp.panel.show()
        QApplication.processEvents()

        # 1. 键盘触发「切换下一视角」（对应 OverlayWindow._quick_box「切源」）
        self.assertEqual(active.watch_source, "local")
        vapp.panel._next_source_btn.setFocus()
        QTest.keyClick(vapp.panel._next_source_btn, Qt.Key.Key_Return)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if active.watch_source == "peer:2":
                break
            time.sleep(0.005)
        self.assertEqual(active.watch_source, "peer:2")

        # 2. 键盘触发「鼠标穿透」（对应 OverlayWindow._quick_box「穿透」）
        self.assertFalse(vapp.overlay.click_through())
        vapp.panel._chk_ct.setFocus()
        QTest.keyClick(vapp.panel._chk_ct, Qt.Key.Key_Space)
        self.assertTrue(vapp.overlay.click_through())

        # 3. 键盘触发方向微调与重置位置
        fake_geo = QRect(0, 0, 1280, 720)
        with patch.object(vapp.overlay, "_screen_geometry", return_value=fake_geo):
            vapp.overlay.resize(480, 296)
            vapp.overlay.move(QPoint(400, 200))
            left_btn = vapp.panel._nudge_buttons["left"]
            left_btn.setFocus()
            QTest.keyClick(left_btn, Qt.Key.Key_Return)
            self.assertEqual(vapp.overlay.pos(), QPoint(400 - NUDGE_STEP, 200))

            down_btn = vapp.panel._nudge_buttons["down"]
            down_btn.setFocus()
            QTest.keyClick(down_btn, Qt.Key.Key_Space)
            self.assertEqual(vapp.overlay.pos(), QPoint(400 - NUDGE_STEP, 200 + NUDGE_STEP))

            vapp.panel._reset_pos_btn.setFocus()
            QTest.keyClick(vapp.panel._reset_pos_btn, Qt.Key.Key_Return)
            self.assertFalse(vapp.overlay._user_moved)

        # 4. 键盘触发「隐藏面板」（对应 OverlayWindow._quick_box「面板」；无系统托盘时退化为最小化防失联）
        self.assertTrue(vapp.panel.isVisible())
        vapp.panel._toggle_panel_btn.setFocus()
        QTest.keyClick(vapp.panel._toggle_panel_btn, Qt.Key.Key_Return)
        if vapp._is_tray_available():
            self.assertFalse(vapp.panel.isVisible())
        else:
            self.assertTrue(vapp.panel.isMinimized())


if __name__ == "__main__":
    unittest.main()
