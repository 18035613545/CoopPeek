# -*- coding: utf-8 -*-
"""键盘无障碍、原生 Qt 语义控件、邀请横幅镜像与无热键面板兜底测试。"""

import copy
import time
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent, QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QLineEdit,
    QProxyStyle,
    QPushButton,
    QScrollBar,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QStyleOptionComboBox,
    QStyleOptionSlider,
    QStyleOptionSpinBox,
)

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.messages import RoomMember, RoomState
from cooppeek.ui import tokens as T
from cooppeek.ui.overlay import NUDGE_STEP, OverlayWindow
from cooppeek.ui.share_picker import ShareSelection
from cooppeek.ui.theme import CoopPeekStyle, apply_theme, build_qss
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import (
    ChannelRailButton,
    HotkeyCaptureEdit,
    HotkeyInputRow,
    MemberRow,
    SourceRow,
    ToggleSwitch,
    get_announcer,
)
from cooppeek.viewer.channel import ChannelSnapshot
from cooppeek.viewer.controller import LAYOUT_PRESETS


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
        self.assertNotIn('[active="true"]', qss)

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
        with patch.object(
            vapp,
            "_open_share_picker",
            return_value=ShareSelection(source_type="monitor", monitor=1),
        ):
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

    def test_set_room_reconciles_source_and_member_rows_preserving_focus(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)

        panel.set_channels([_sample_snapshot()], 0)
        initial_members = [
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
                sharing=False,
                watching="local",
                stale=False,
            ),
        ]
        panel.set_room("小队", initial_members, "local")
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        # 1. 聚焦队友 SourceRow，在 watch_source 与成员状态刷新后保持同一控件实例与焦点
        src_p2 = panel._source_rows["peer:2"]
        src_p2.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), src_p2)

        updated_members = [
            RoomMember(
                id="peer:2",
                name="小明（更新）",
                addr="10.0.0.2",
                sharing=True,
                watching="local",
                stale=True,
            ),
            RoomMember(
                id="peer:3",
                name="小红",
                addr="10.0.0.3",
                sharing=True,
                watching="peer:2",
                stale=False,
            ),
        ]
        panel.set_room("小队", updated_members, "peer:2")
        QApplication.processEvents()

        self.assertIs(panel._source_rows["peer:2"], src_p2)
        self.assertIs(panel.focusWidget(), src_p2)
        self.assertTrue(src_p2.isChecked())
        self.assertEqual(src_p2.accessibleName(), "小明（更新）")
        self.assertEqual(src_p2.accessibleDescription(), "画面静默")

        # 2. 聚焦 MemberRow 操作按钮，当队友在「请他共享」与「观看」间切换时原地复用并保留焦点
        mrow_p3 = panel._member_rows["peer:3"]
        self.assertIsInstance(mrow_p3, MemberRow)
        btn_p3 = mrow_p3.action_btn
        self.assertIsNotNone(btn_p3)
        assert btn_p3 is not None
        self.assertEqual(btn_p3.text(), "观看")
        btn_p3.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), btn_p3)

        toggled_members = [
            updated_members[0],
            RoomMember(
                id="peer:3",
                name="小红",
                addr="10.0.0.3",
                sharing=False,
                watching="peer:2",
                stale=False,
            ),
        ]
        panel.set_room("小队", toggled_members, "peer:2")
        QApplication.processEvents()

        self.assertIs(panel._member_rows["peer:3"], mrow_p3)
        self.assertIs(panel._member_rows["peer:3"].action_btn, btn_p3)
        self.assertIs(panel.focusWidget(), btn_p3)
        self.assertEqual(btn_p3.text(), "请他共享")
        self.assertIn("请他共享", btn_p3.accessibleName())

    def test_set_channels_add_and_reorder_preserves_rail_button_focus_and_click_index(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)

        s1 = ChannelSnapshot(
            name="主房",
            addr="127.0.0.1:5701",
            status="receiving",
            auth_msg="",
            fps=60.0,
            latency_ms=12.0,
            latency_p50=11.0,
            latency_p95=18.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队1",
        )
        s2 = ChannelSnapshot(
            name="二房",
            addr="127.0.0.1:5702",
            status="connecting",
            auth_msg="",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队2",
        )
        s3 = ChannelSnapshot(
            name="三房",
            addr="127.0.0.1:5703",
            status="disconnected",
            auth_msg="",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队3",
        )

        panel.set_channels([s1, s2], 0)
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        btn1 = panel._rail_buttons[0]
        btn2 = panel._rail_buttons[1]
        btn2._btn.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), btn2._btn)

        # 添加频道后，聚焦的 ChannelRailButton 保持同一实例与焦点
        panel.set_channels([s1, s2, s3], 0)
        QApplication.processEvents()
        self.assertIs(panel._rail_buttons[1], btn2)
        self.assertIs(panel.focusWidget(), btn2._btn)

        # 重排频道后，聚焦按钮仍保持焦点，且点击发射最新索引
        panel.set_channels([s3, s2, s1], 2)
        QApplication.processEvents()
        self.assertIs(panel._rail_buttons[1], btn2)
        self.assertIs(panel._rail_buttons[2], btn1)
        self.assertIs(panel.focusWidget(), btn2._btn)

        selected: list[int] = []
        panel.sig_select_channel.connect(selected.append)
        btn1._btn.click()
        btn2._btn.click()
        self.assertEqual(selected, [2, 1])

        # 验证重排后顺序 Tab 与视觉顺序一致（s3 -> s2 -> s1）
        panel._rail_buttons[0]._btn.setFocus()
        QApplication.processEvents()
        QTest.keyClick(panel._rail_buttons[0]._btn, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), btn2._btn)
        QTest.keyClick(btn2._btn, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), btn1._btn)

    def test_removing_focused_source_member_or_channel_moves_focus_to_adjacent_sibling(
        self,
    ) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)

        s1 = _sample_snapshot()
        s2 = ChannelSnapshot(
            name="二房",
            addr="127.0.0.1:5702",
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
        s3 = ChannelSnapshot(
            name="三房",
            addr="127.0.0.1:5703",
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
        m2 = RoomMember(id="peer:2", name="小明", addr="10.0.0.2", sharing=True, watching="local")
        m3 = RoomMember(id="peer:3", name="小红", addr="10.0.0.3", sharing=True, watching="local")
        m4 = RoomMember(id="peer:4", name="小刚", addr="10.0.0.4", sharing=False, watching="local")

        panel.set_channels([s1, s2, s3], 0)
        panel.set_room("小队", [m2, m3, m4], "local")
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        # 1. 移除聚焦的中间 SourceRow -> 焦点移到下一个兄弟 SourceRow
        panel._source_rows["peer:2"].setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._source_rows["peer:2"])
        panel.set_room("小队", [m3, m4], "local")
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._source_rows["peer:3"])

        # 2. 移除聚焦的最后一个 SourceRow -> 焦点移到上一个兄弟 SourceRow（local）
        panel.set_room("小队", [m4], "local")
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._source_rows["local"])

        # 3. 移除聚焦的 MemberRow -> 焦点移到下一个兄弟或前一个兄弟，永不为 None
        panel.set_room("小队", [m2, m3, m4], "local")
        QApplication.processEvents()
        btn_m3 = panel._member_rows["peer:3"].action_btn
        assert btn_m3 is not None
        btn_m3.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), btn_m3)

        panel.set_room("小队", [m2, m4], "local")
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._member_rows["peer:4"].action_btn)

        # 移除最后一个聚焦的 MemberRow -> 焦点移到前一个兄弟 m2
        panel.set_room("小队", [m2], "local")
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._member_rows["peer:2"].action_btn)

        # 4. 移除聚焦的中间 ChannelRailButton -> 焦点移到下一个兄弟 s3，再移除 s3 -> 移到 s1
        panel._rail_buttons[1]._btn.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._rail_buttons[1]._btn)

        panel.set_channels([s1, s3], 0)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._rail_buttons[1]._btn)

        panel.set_channels([s1], 0)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._rail_buttons[0]._btn)
        self.assertIsNotNone(panel.focusWidget())

    def test_removing_last_channel_moves_focus_from_remove_or_share_btn_to_empty_cta_or_add(
        self,
    ) -> None:
        for focused_attr in ("_remove_btn", "_share_btn"):
            with self.subTest(focused_attr=focused_attr):
                panel = ViewerPanelWindow()
                self.addCleanup(panel.close)

                panel.set_channels([_sample_snapshot()], 0)
                panel.show()
                panel.activateWindow()
                QApplication.processEvents()

                btn = getattr(panel, focused_attr)
                btn.setFocus()
                QApplication.processEvents()
                self.assertIs(panel.focusWidget(), btn)

                panel.set_channels([], 0)
                QApplication.processEvents()

                self.assertFalse(panel._remove_btn.isEnabled())
                self.assertFalse(panel._share_btn.isEnabled())
                focused = panel.focusWidget()
                self.assertIsNotNone(focused)
                self.assertIn(focused, (panel._empty_cta_btn, panel._add_btn))
                assert focused is not None
                self.assertTrue(focused.isEnabled())

    def test_member_share_request_cooldown_and_share_busy_move_focus_before_disabling(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)

        panel.set_channels([_sample_snapshot()], 0)
        members = [
            RoomMember(id="peer:2", name="小明", addr="10.0.0.2", sharing=False, watching="local"),
            RoomMember(id="peer:3", name="小红", addr="10.0.0.3", sharing=False, watching="local"),
        ]
        panel.set_room("小队", members, "local")
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        btn_p2 = panel._member_request_buttons["peer:2"]
        btn_p3 = panel._member_request_buttons["peer:3"]
        btn_p2.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), btn_p2)

        # 键盘 Enter 激活「请他共享」：在按钮禁用前将焦点移到下一个可用兄弟控件
        QTest.keyClick(btn_p2, Qt.Key.Key_Return)
        QApplication.processEvents()
        self.assertFalse(btn_p2.isEnabled())
        self.assertIs(panel.focusWidget(), btn_p3)

        # 再次激活最后一个成员按钮：在禁用前焦点移到侧栏下一个可用控件（_share_btn）
        QTest.keyClick(btn_p3, Qt.Key.Key_Return)
        QApplication.processEvents()
        self.assertFalse(btn_p3.isEnabled())
        self.assertIs(panel.focusWidget(), panel._share_btn)
        self.assertTrue(panel._share_btn.isEnabled())

        # set_share_state(..., pending=True) 禁用 _share_btn 前应迁移焦点到有效可用控件
        panel.set_share_state(True, pending=True)
        QApplication.processEvents()
        self.assertFalse(panel._share_btn.isEnabled())
        focused_after_pending = panel.focusWidget()
        self.assertIsNotNone(focused_after_pending)
        assert focused_after_pending is not None
        self.assertTrue(focused_after_pending.isEnabled())
        self.assertIsNot(focused_after_pending, panel._share_btn)

    def test_layout_preset_buttons_expose_native_checkable_and_checked_state(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)
        panel.set_channels([_sample_snapshot()], 0)
        panel.show()
        QApplication.processEvents()

        def _assert_checked_preset(expected_key: str | None) -> None:
            for key, btn in panel._preset_buttons.items():
                expected = key == expected_key
                self.assertTrue(btn.isCheckable())
                self.assertEqual(btn.isChecked(), expected)
                iface = QAccessible.queryAccessibleInterface(btn)
                self.assertIsNotNone(iface)
                assert iface is not None
                state = iface.state()
                self.assertTrue(bool(state.checkable))
                self.assertEqual(bool(state.checked), expected)

        # 匹配预设宽度（含 ±6 px 容差）时仅对应预设按钮选中
        for key, (_label, width, _alpha) in LAYOUT_PRESETS.items():
            panel.set_width_value(width)
            QApplication.processEvents()
            _assert_checked_preset(key)

        # 滑块拖到距离所有预设超过 6 px 的自定义宽度时，所有预设按钮全部取消选中
        panel._width_slider.setValue(520)
        QApplication.processEvents()
        _assert_checked_preset(None)

        # 点击预设按钮发射信号且重复点击已选中预设不会将其反选
        clicked_keys: list[str] = []
        panel.sig_preset_clicked.connect(clicked_keys.append)
        panel._preset_buttons["standard"].click()
        QApplication.processEvents()
        _assert_checked_preset("standard")
        panel._preset_buttons["standard"].click()
        QApplication.processEvents()
        _assert_checked_preset("standard")
        self.assertEqual(clicked_keys, ["standard", "standard"])

    def test_channel_rail_button_and_panel_expose_native_checkable_and_checked_state(self) -> None:
        # 1. 独立 ChannelRailButton：构造、set_state 与重复点击已激活按钮
        rail = ChannelRailButton("主房", status="receiving", active=True)
        rail.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(rail.close)
        rail.show()
        QApplication.processEvents()

        self.assertTrue(rail._btn.isCheckable())
        self.assertTrue(rail._btn.isChecked())
        iface = QAccessible.queryAccessibleInterface(rail._btn)
        self.assertIsNotNone(iface)
        assert iface is not None
        self.assertTrue(bool(iface.state().checkable))
        self.assertTrue(bool(iface.state().checked))
        self.assertIn("主房", rail._btn.accessibleName())
        self.assertIn("当前频道", rail._btn.accessibleName())

        # 重复点击当前活跃频道按钮不会将其反选
        clicks: list[int] = []
        rail.clicked.connect(lambda: clicks.append(1))
        rail._btn.click()
        QApplication.processEvents()
        self.assertEqual(len(clicks), 1)
        self.assertTrue(rail._btn.isChecked())
        self.assertTrue(bool(iface.state().checked))

        # set_state 切换为非活跃且需要登录时同步更新 checked 与无障碍名称
        rail.set_state("auth", active=False, auth_required=True)
        QApplication.processEvents()
        self.assertFalse(rail._btn.isChecked())
        self.assertFalse(bool(iface.state().checked))
        self.assertIn("需要登录", rail._btn.accessibleName())

        rail.set_state("receiving", active=True, auth_required=False)
        QApplication.processEvents()
        self.assertTrue(rail._btn.isChecked())
        self.assertTrue(bool(iface.state().checked))

        # 2. ViewerPanelWindow.set_channels 互斥协调
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        s1 = _sample_snapshot()
        s2 = ChannelSnapshot(
            name="二房",
            addr="127.0.0.1:5702",
            status="auth",
            auth_msg="需要登录",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队2",
            auth_pending=True,
        )
        panel.set_channels([s1, s2], 0)
        panel.show()
        QApplication.processEvents()

        def _assert_active_rail(expected_idx: int) -> None:
            for idx, rbtn in enumerate(panel._rail_buttons):
                expected = idx == expected_idx
                self.assertTrue(rbtn._btn.isCheckable())
                self.assertEqual(rbtn._btn.isChecked(), expected)
                r_iface = QAccessible.queryAccessibleInterface(rbtn._btn)
                self.assertIsNotNone(r_iface)
                assert r_iface is not None
                self.assertTrue(bool(r_iface.state().checkable))
                self.assertEqual(bool(r_iface.state().checked), expected)

        _assert_active_rail(0)
        panel._rail_buttons[0]._btn.click()
        QApplication.processEvents()
        _assert_active_rail(0)

        panel.set_channels([s1, s2], 1)
        QApplication.processEvents()
        _assert_active_rail(1)
        self.assertIn("需要登录", panel._rail_buttons[1]._btn.accessibleName())

    def test_apply_theme_sets_dark_palette_and_cooppeek_proxy_style(self) -> None:
        app = QApplication.instance()
        self.assertIsInstance(app, QApplication)
        assert isinstance(app, QApplication)

        apply_theme(app)
        self.assertEqual(
            app.palette().color(QPalette.ColorRole.PlaceholderText).name().upper(),
            T.FG_TERTIARY.upper(),
        )
        self.assertEqual(
            app.palette().color(QPalette.ColorRole.Base).name().upper(),
            T.BG_INPUT.upper(),
        )
        self.assertEqual(app.property("_cooppeek_style_name"), "CoopPeekStyle")

        proxy = CoopPeekStyle()
        self.assertIsInstance(proxy, QProxyStyle)
        self.assertEqual(proxy.objectName(), "CoopPeekStyle")

    def test_checked_checkbox_renders_checkmark_and_preserves_toggle_switch(self) -> None:
        chk = QCheckBox("启用选项")
        chk.setChecked(True)
        chk.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(chk.close)
        chk.resize(140, 28)
        chk.show()
        QApplication.processEvents()

        opt = QStyleOptionButton()
        chk.initStyleOption(opt)
        ind_rect = chk.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, opt, chk)
        self.assertGreaterEqual(ind_rect.width(), 18)
        self.assertGreaterEqual(ind_rect.height(), 18)

        img = chk.grab().toImage()
        target_white = QColor(T.FG_ON_ACCENT)
        colors: set[tuple[int, int, int]] = set()
        has_white_glyph = False
        for y in range(ind_rect.top() + 2, ind_rect.bottom() - 1):
            for x in range(ind_rect.left() + 2, ind_rect.right() - 1):
                c = img.pixelColor(x, y)
                colors.add((c.red(), c.green(), c.blue()))
                if (
                    abs(c.red() - target_white.red()) <= 35
                    and abs(c.green() - target_white.green()) <= 35
                    and abs(c.blue() - target_white.blue()) <= 35
                ):
                    has_white_glyph = True
        self.assertGreater(len(colors), 2, "已勾选复选框指示器内部像素应非均匀以包含对勾图形")
        self.assertTrue(has_white_glyph, "已勾选复选框应绘制 FG_ON_ACCENT 白色矢量对勾")

        ts = ToggleSwitch("胶囊开关")
        ts.setChecked(True)
        ts.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ts.close)
        ts.show()
        QApplication.processEvents()
        ts_img = ts.grab().toImage()
        accent = QColor(T.ACCENT)
        found_accent = any(
            abs(ts_img.pixelColor(x, ts_img.height() // 2).red() - accent.red()) <= 20
            and abs(ts_img.pixelColor(x, ts_img.height() // 2).blue() - accent.blue()) <= 20
            for x in range(ts_img.width())
        )
        self.assertTrue(found_accent, "ToggleSwitch 自定义胶囊绘制应保持完整")

    def test_spinbox_and_double_spinbox_subcontrol_rects_meet_24px_without_overlap(self) -> None:
        proxy = CoopPeekStyle()
        for cls in (QSpinBox, QDoubleSpinBox):
            with self.subTest(widget=cls.__name__):
                sp = cls()
                sp.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                self.addCleanup(sp.close)
                sp.resize(180, 32)
                sp.show()
                QApplication.processEvents()

                opt = QStyleOptionSpinBox()
                sp.initStyleOption(opt)

                # 1. 通过当前激活样式（QStyleSheetStyle + CoopPeekStyle）查询
                st = sp.style()
                up = st.subControlRect(
                    QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxUp, sp
                )
                dn = st.subControlRect(
                    QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxDown, sp
                )
                ed = st.subControlRect(
                    QStyle.ComplexControl.CC_SpinBox,
                    opt,
                    QStyle.SubControl.SC_SpinBoxEditField,
                    sp,
                )
                self.assertGreaterEqual(up.width(), T.MIN_TARGET_SIZE)
                self.assertGreaterEqual(up.height(), T.MIN_TARGET_SIZE)
                self.assertGreaterEqual(dn.width(), T.MIN_TARGET_SIZE)
                self.assertGreaterEqual(dn.height(), T.MIN_TARGET_SIZE)
                self.assertFalse(up.intersects(dn), "SpinBox 上下步进按钮不得重叠")
                self.assertFalse(ed.intersects(up), "SpinBox 编辑区不得与上按钮重叠")
                self.assertLessEqual(ed.right(), dn.left(), "SpinBox 编辑区不得侵入下按钮区域")

                # 2. 直接校验 CoopPeekStyle.subControlRect 严格互不重叠
                p_up = proxy.subControlRect(
                    QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxUp, sp
                )
                p_dn = proxy.subControlRect(
                    QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxDown, sp
                )
                p_ed = proxy.subControlRect(
                    QStyle.ComplexControl.CC_SpinBox,
                    opt,
                    QStyle.SubControl.SC_SpinBoxEditField,
                    sp,
                )
                self.assertGreaterEqual(p_up.width(), T.MIN_TARGET_SIZE)
                self.assertGreaterEqual(p_up.height(), T.MIN_TARGET_SIZE)
                self.assertGreaterEqual(p_dn.width(), T.MIN_TARGET_SIZE)
                self.assertGreaterEqual(p_dn.height(), T.MIN_TARGET_SIZE)
                self.assertFalse(p_up.intersects(p_dn))
                self.assertFalse(p_ed.intersects(p_dn))
                self.assertFalse(p_ed.intersects(p_up))

    def test_combobox_and_spinbox_arrows_visible_in_enabled_and_disabled_states(self) -> None:
        def _has_near_color(img_obj: object, rect: QRect, target_hex: str, tol: int = 45) -> bool:
            target = QColor(target_hex)
            for y in range(rect.top() + 2, rect.bottom() - 1):
                for x in range(rect.left() + 2, rect.right() - 1):
                    c = img_obj.pixelColor(x, y)  # type: ignore[attr-defined]
                    if (
                        abs(c.red() - target.red()) <= tol
                        and abs(c.green() - target.green()) <= tol
                        and abs(c.blue() - target.blue()) <= tol
                    ):
                        return True
            return False

        for enabled, expected_hex in ((True, T.FG_SECONDARY), (False, T.FG_DISABLED)):
            with self.subTest(enabled=enabled):
                cb = QComboBox()
                cb.addItems(["选项一", "选项二"])
                cb.setEnabled(enabled)
                cb.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                self.addCleanup(cb.close)
                cb.resize(160, 32)
                cb.show()
                QApplication.processEvents()
                cb_opt = QStyleOptionComboBox()
                cb.initStyleOption(cb_opt)
                arrow_rect = cb.style().subControlRect(
                    QStyle.ComplexControl.CC_ComboBox,
                    cb_opt,
                    QStyle.SubControl.SC_ComboBoxArrow,
                    cb,
                )
                self.assertTrue(
                    _has_near_color(cb.grab().toImage(), arrow_rect, expected_hex),
                    "QComboBox (enabled=%s) 未渲染预期箭头色 %s" % (enabled, expected_hex),
                )

                for cls in (QSpinBox, QDoubleSpinBox):
                    sp = cls()
                    sp.setRange(0, 100)
                    sp.setValue(50)
                    sp.setEnabled(enabled)
                    sp.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                    self.addCleanup(sp.close)
                    sp.resize(180, 32)
                    sp.show()
                    QApplication.processEvents()
                    sp_opt = QStyleOptionSpinBox()
                    sp.initStyleOption(sp_opt)
                    sp_img = sp.grab().toImage()
                    for sc in (QStyle.SubControl.SC_SpinBoxUp, QStyle.SubControl.SC_SpinBoxDown):
                        r = sp.style().subControlRect(
                            QStyle.ComplexControl.CC_SpinBox, sp_opt, sc, sp
                        )
                        self.assertTrue(
                            _has_near_color(sp_img, r, expected_hex),
                            "%s (enabled=%s) 步进箭头未渲染预期色 %s"
                            % (cls.__name__, enabled, expected_hex),
                        )

    def test_scrollbar_exposes_24px_hit_target_with_centered_slim_thumb(self) -> None:
        sb_v = QScrollBar(Qt.Orientation.Vertical)
        sb_v.setRange(0, 200)
        sb_v.setValue(50)
        sb_v.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(sb_v.close)
        sb_v.resize(T.MIN_TARGET_SIZE, 120)
        sb_v.show()
        QApplication.processEvents()

        v_opt = QStyleOptionSlider()
        sb_v.initStyleOption(v_opt)
        v_slider = sb_v.style().subControlRect(
            QStyle.ComplexControl.CC_ScrollBar, v_opt, QStyle.SubControl.SC_ScrollBarSlider, sb_v
        )
        self.assertGreaterEqual(v_slider.width(), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(v_slider.height(), T.MIN_TARGET_SIZE)

        v_img = sb_v.grab().toImage()
        mid_y = v_slider.center().y()
        thumb_color = QColor(T.BORDER_INPUT)
        thumb_xs = [
            x
            for x in range(v_slider.left(), v_slider.right() + 1)
            if abs(v_img.pixelColor(x, mid_y).red() - thumb_color.red()) <= 30
            and abs(v_img.pixelColor(x, mid_y).green() - thumb_color.green()) <= 30
            and abs(v_img.pixelColor(x, mid_y).blue() - thumb_color.blue()) <= 30
        ]
        self.assertGreaterEqual(len(thumb_xs), 6)
        self.assertLessEqual(len(thumb_xs), 10)
        self.assertGreater(thumb_xs[0], v_slider.left() + 4)
        self.assertLess(thumb_xs[-1], v_slider.right() - 4)

        sb_h = QScrollBar(Qt.Orientation.Horizontal)
        sb_h.setRange(0, 200)
        sb_h.setValue(50)
        sb_h.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(sb_h.close)
        sb_h.resize(160, T.MIN_TARGET_SIZE)
        sb_h.show()
        QApplication.processEvents()

        h_opt = QStyleOptionSlider()
        sb_h.initStyleOption(h_opt)
        h_slider = sb_h.style().subControlRect(
            QStyle.ComplexControl.CC_ScrollBar, h_opt, QStyle.SubControl.SC_ScrollBarSlider, sb_h
        )
        self.assertGreaterEqual(h_slider.width(), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(h_slider.height(), T.MIN_TARGET_SIZE)

    def test_hotkey_capture_edit_record_cancel_clear_and_reject_invalid(self) -> None:
        edit = HotkeyCaptureEdit("Ctrl+Alt+S")
        edit.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(edit.close)
        edit.show()
        edit.setFocus()
        QApplication.processEvents()

        recorded: list[str] = []
        rec_states: list[bool] = []
        invalid_msgs: list[str] = []
        edit.hotkey_recorded.connect(recorded.append)
        edit.recording_changed.connect(rec_states.append)
        edit.invalid_input.connect(invalid_msgs.append)

        # 1. 点击进入录制态，仅按修饰键或无修饰主键均不退出录制、不发出损坏绑定
        QTest.mouseClick(edit, Qt.MouseButton.LeftButton)
        self.assertTrue(edit.is_recording())
        self.assertTrue(bool(edit.property("recording")))
        self.assertEqual(rec_states, [True])

        QTest.keyClick(edit, Qt.Key.Key_Control, Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(edit.is_recording())
        self.assertEqual(recorded, [])

        QTest.keyClick(edit, Qt.Key.Key_A)
        self.assertTrue(edit.is_recording())
        self.assertEqual(recorded, [])
        self.assertEqual(len(invalid_msgs), 1)

        # 2. 按 Esc 取消录制并恢复原快捷键
        QTest.keyClick(edit, Qt.Key.Key_Escape)
        self.assertFalse(edit.is_recording())
        self.assertFalse(bool(edit.property("recording")))
        self.assertEqual(edit.text(), "Ctrl+Alt+S")
        self.assertEqual(recorded, [])
        self.assertEqual(rec_states, [True, False])

        # 3. 键盘 Enter 进入录制态，按下组合键 Alt+Left 规范化为 Alt+←
        QTest.keyClick(edit, Qt.Key.Key_Return)
        self.assertTrue(edit.is_recording())
        QTest.keyClick(edit, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
        self.assertFalse(edit.is_recording())
        self.assertEqual(edit.text(), "Alt+←")
        self.assertEqual(edit.hotkey(), "Alt+←")
        self.assertEqual(recorded, ["Alt+←"])

        # 4. 键盘 Space 进入录制态，按 Backspace 清除绑定
        QTest.keyClick(edit, Qt.Key.Key_Space)
        self.assertTrue(edit.is_recording())
        QTest.keyClick(edit, Qt.Key.Key_Backspace)
        self.assertFalse(edit.is_recording())
        self.assertEqual(edit.text(), "")
        self.assertEqual(edit.hotkey(), "")
        self.assertEqual(recorded, ["Alt+←", ""])

    def test_viewer_panel_hotkey_conflicts_and_tab_navigation(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)
        panel.set_channels([_sample_snapshot()], 0)
        panel.show()
        QApplication.processEvents()

        share_row = panel._hotkey_rows["toggle_share"]
        share_edit = panel._hotkey_inputs["toggle_share"]
        overlay_edit = panel._hotkey_inputs["toggle_overlay"]
        self.assertIsInstance(share_row, HotkeyInputRow)
        self.assertIsInstance(share_edit, QLineEdit)
        self.assertEqual(share_edit.text(), "Ctrl+Alt+S")

        base_desc = share_edit.accessibleDescription()
        self.assertIn("启停屏幕共享", base_desc)
        self.assertNotIn("系统热键冲突", base_desc)

        # 冲突提示应同步设置徽章可见性、输入框 conflict 动态属性、三层无障碍描述并经 announcer 通知
        get_announcer().reset()
        with patch("cooppeek.ui.widgets.QAccessible.updateAccessibility") as mock_a11y:
            panel.set_hotkey_conflicts(["Ctrl+Alt+S"])
        self.assertTrue(bool(share_edit.property("conflict")))
        self.assertTrue(panel._hotkey_conflict_badges["toggle_share"].isVisible())
        self.assertIn("系统热键冲突", share_edit.accessibleDescription())
        self.assertIn("启停屏幕共享", share_edit.accessibleDescription())
        self.assertFalse(bool(overlay_edit.property("conflict")))
        self.assertFalse(panel._hotkey_conflict_badges["toggle_overlay"].isVisible())
        self.assertNotIn("系统热键冲突", overlay_edit.accessibleDescription())
        desc_events = [
            call.args[0]
            for call in mock_a11y.call_args_list
            if call.args[0].object() is share_edit
            and call.args[0].type() == QAccessible.Event.DescriptionChanged
        ]
        self.assertTrue(desc_events, "冲突态变更必须向辅助技术派发 DescriptionChanged")

        panel.set_hotkey_conflicts([])
        self.assertFalse(bool(share_edit.property("conflict")))
        self.assertFalse(panel._hotkey_conflict_badges["toggle_share"].isVisible())
        self.assertNotIn("系统热键冲突", share_edit.accessibleDescription())
        self.assertIn("启停屏幕共享", share_edit.accessibleDescription())

        # 未修改行的应用/还原按钮处于禁用态，Tab 遍历在相邻热键输入框之间顺畅移动
        stage_edit = panel._hotkey_inputs["toggle_stage_fullscreen"]
        overlay_edit.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), overlay_edit)
        QTest.keyClick(overlay_edit, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), stage_edit)
        QTest.keyClick(stage_edit, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), share_edit)

        # QSS 应包含录制态与冲突态规则
        qss = build_qss()
        self.assertIn('QLineEdit[recording="true"]', qss)
        self.assertIn('QLineEdit[conflict="true"]', qss)

    def test_viewer_app_pauses_hotkeys_during_capture_and_reloads_on_exit(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = []
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        fake_mgr = MagicMock()
        vapp._hotkeys = fake_mgr

        vapp.panel.set_channels([_sample_snapshot()], 0)
        vapp.panel.show()
        QApplication.processEvents()

        # 录制信号暂停/恢复全局热键钩子
        vapp.panel.sig_hotkey_capture_changed.emit(True)
        fake_mgr.stop.assert_called_once()
        fake_mgr.reload.assert_not_called()
        vapp.panel.sig_hotkey_capture_changed.emit(False)
        fake_mgr.reload.assert_called_once_with(vapp.controller.hotkey_bindings)

        # 通过 HotkeyInputRow 输入 Ctrl+Shift+F9 并按回车 -> 持久化并重载热键，显示成功横幅
        fake_mgr.reset_mock()
        share_edit = vapp.panel._hotkey_inputs["toggle_share"]
        share_edit.setFocus()
        share_edit.setText("Ctrl+Shift+F9")
        QTest.keyClick(share_edit, Qt.Key.Key_Return)
        QApplication.processEvents()
        self.assertEqual(
            vapp.controller.effective_hotkey_bindings()["toggle_share"], "Ctrl+Shift+F9"
        )
        fake_mgr.reload.assert_called_once_with(vapp.controller.hotkey_bindings)
        self.assertTrue(vapp.panel.hotkey_validation_banner.isVisible())
        self.assertEqual(vapp.panel.hotkey_validation_banner.severity(), "success")
        self.assertIn("[成功]", vapp.panel.hotkey_validation_banner.text())

    def test_hotkey_input_row_inline_validation_preserves_text_and_focus(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = []
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        vapp.panel.set_channels([_sample_snapshot()], 0)
        vapp.panel.show()
        QApplication.processEvents()

        panel_row = vapp.panel._hotkey_rows["toggle_panel"]
        panel_edit = panel_row.edit
        banner = vapp.panel.hotkey_validation_banner

        # 1. 输入无效热键 "X" 并按回车 -> 保留文本、显示 [错误] 与格式建议、保持焦点、仅由横幅立即播报
        get_announcer().reset()
        panel_edit.setFocus()
        panel_edit.setText("X")
        with patch("cooppeek.ui.widgets.QAccessible.updateAccessibility") as mock_a11y:
            QTest.keyClick(panel_edit, Qt.Key.Key_Return)
            QApplication.processEvents()

        self.assertEqual(panel_edit.text(), "X")
        self.assertTrue(panel_row.is_dirty())
        self.assertTrue(panel_row.unsaved_badge.isVisible())
        self.assertTrue(banner.isVisible())
        self.assertEqual(banner.severity(), "error")
        self.assertIn("[错误]", banner.text())
        self.assertIn("显隐控制面板", banner.text())
        self.assertIn("Ctrl+Alt+X", banner.text())
        self.assertIs(vapp.panel.focusWidget(), panel_edit)
        self.assertIn("显隐控制面板", panel_edit.accessibleDescription())
        self.assertIn("[错误]", panel_edit.accessibleDescription())
        alert_targets = [
            call.args[0].object()
            for call in mock_a11y.call_args_list
            if call.args[0].type() == QAccessible.Event.Alert
        ]
        self.assertEqual(alert_targets, [banner])

        # 2. 输入不支持的按键 "Ctrl+BadKey" 并点击「应用」按钮 -> 保留文本并将焦点移回失败输入框
        panel_edit.setText("Ctrl+BadKey")
        panel_row.apply_btn.setFocus()
        QApplication.processEvents()
        QTest.mouseClick(panel_row.apply_btn, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        self.assertEqual(panel_edit.text(), "Ctrl+BadKey")
        self.assertIn("BadKey", banner.text())
        self.assertIn("Ctrl+Alt+X", banner.text())
        self.assertIs(vapp.panel.focusWidget(), panel_edit)

        # 3. 输入已被其他动作占用的快捷键 -> 横幅指明冲突动作名并保留可编辑文本
        panel_edit.setText("Ctrl+Alt+O")
        QTest.keyClick(panel_edit, Qt.Key.Key_Return)
        QApplication.processEvents()
        self.assertEqual(panel_edit.text(), "Ctrl+Alt+O")
        self.assertIn("显隐悬浮窗", banner.text())
        self.assertIn("显隐控制面板", banner.text())
        self.assertIs(vapp.panel.focusWidget(), panel_edit)

        # 4. 在同时存在系统热键冲突时按 Esc 还原 -> 恢复已保存热键、清除错误横幅、保留基础提示与冲突描述
        vapp.panel.set_hotkey_conflicts(["Ctrl+Alt+P"])
        self.assertIn("系统热键冲突", panel_edit.accessibleDescription())
        self.assertIn("[错误]", panel_edit.accessibleDescription())

        QTest.keyClick(panel_edit, Qt.Key.Key_Escape)
        QApplication.processEvents()
        self.assertEqual(panel_edit.text(), "Ctrl+Alt+P")
        self.assertFalse(panel_row.is_dirty())
        self.assertFalse(panel_row.unsaved_badge.isVisible())
        self.assertFalse(banner.isVisible())
        self.assertNotIn("[错误]", panel_edit.accessibleDescription())
        self.assertIn("系统热键冲突", panel_edit.accessibleDescription())
        self.assertIn("显隐控制面板", panel_edit.accessibleDescription())

    def test_hotkey_input_row_tab_away_preserves_unsaved_and_revert_button_restores(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = []
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        vapp.panel.set_channels([_sample_snapshot()], 0)
        vapp.panel.show()
        QApplication.processEvents()

        overlay_row = vapp.panel._hotkey_rows["toggle_overlay"]
        overlay_edit = overlay_row.edit
        banner = vapp.panel.hotkey_validation_banner

        # 修改文本后按 Tab 离开：不触发校验、不覆盖输入、不抢回焦点、保留未保存提示
        overlay_edit.setFocus()
        overlay_edit.setText("Ctrl+Shift+Z")
        QApplication.processEvents()
        self.assertTrue(overlay_row.is_dirty())
        self.assertTrue(overlay_row.unsaved_badge.isVisible())
        self.assertTrue(overlay_row.apply_btn.isEnabled())
        self.assertTrue(overlay_row.revert_btn.isEnabled())

        QTest.keyClick(overlay_edit, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIsNot(vapp.panel.focusWidget(), overlay_edit)
        self.assertEqual(overlay_edit.text(), "Ctrl+Shift+Z")
        self.assertTrue(overlay_row.unsaved_badge.isVisible())
        self.assertFalse(banner.isVisible())
        self.assertEqual(
            vapp.controller.effective_hotkey_bindings()["toggle_overlay"], "Ctrl+Alt+O"
        )

        # 点击「还原」按钮恢复已保存绑定并隐藏未保存提示
        QTest.mouseClick(overlay_row.revert_btn, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        self.assertEqual(overlay_edit.text(), "Ctrl+Alt+O")
        self.assertFalse(overlay_row.is_dirty())
        self.assertFalse(overlay_row.unsaved_badge.isVisible())
        self.assertFalse(overlay_row.apply_btn.isEnabled())
        self.assertFalse(overlay_row.revert_btn.isEnabled())

    def test_hotkey_input_row_keyboard_apply_and_revert_restore_focus_and_announce(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = []
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        vapp.panel.set_channels([_sample_snapshot()], 0)
        vapp.panel.show()
        QApplication.processEvents()

        overlay_row = vapp.panel._hotkey_rows["toggle_overlay"]
        overlay_edit = overlay_row.edit
        panel_row = vapp.panel._hotkey_rows["toggle_panel"]
        panel_edit = panel_row.edit
        banner = vapp.panel.hotkey_validation_banner

        # 1. 键盘聚焦「应用」按钮并按空格保存有效热键 -> 按钮禁用后焦点迁回行内输入框
        overlay_edit.setFocus()
        overlay_edit.setText("Ctrl+Shift+F9")
        QApplication.processEvents()
        self.assertTrue(overlay_row.apply_btn.isEnabled())
        overlay_row.apply_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(vapp.panel.focusWidget(), overlay_row.apply_btn)

        QTest.keyClick(overlay_row.apply_btn, Qt.Key.Key_Space)
        QApplication.processEvents()
        self.assertEqual(
            vapp.controller.effective_hotkey_bindings()["toggle_overlay"], "Ctrl+Shift+F9"
        )
        self.assertFalse(overlay_row.apply_btn.isEnabled())
        self.assertFalse(overlay_row.revert_btn.isEnabled())
        self.assertIs(vapp.panel.focusWidget(), overlay_edit)

        # 2. 键盘聚焦「还原」按钮并按空格还原 -> 焦点迁回输入框、横幅隐藏、整行发出礼貌播报
        get_announcer().reset()
        vapp.panel.clear_hotkey_validation()
        overlay_edit.setText("Ctrl+Shift+Z")
        QApplication.processEvents()
        overlay_row.revert_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(vapp.panel.focusWidget(), overlay_row.revert_btn)

        with patch("cooppeek.ui.widgets.QAccessible.updateAccessibility") as mock_a11y:
            QTest.keyClick(overlay_row.revert_btn, Qt.Key.Key_Space)
            QApplication.processEvents()

        self.assertEqual(overlay_edit.text(), "Ctrl+Shift+F9")
        self.assertFalse(overlay_row.apply_btn.isEnabled())
        self.assertFalse(overlay_row.revert_btn.isEnabled())
        self.assertIs(vapp.panel.focusWidget(), overlay_edit)
        self.assertFalse(banner.isVisible())
        desc_targets = [
            call.args[0].object()
            for call in mock_a11y.call_args_list
            if call.args[0].type() == QAccessible.Event.DescriptionChanged
        ]
        alert_targets = [
            call.args[0].object()
            for call in mock_a11y.call_args_list
            if call.args[0].type() == QAccessible.Event.Alert
        ]
        self.assertIn(overlay_row, desc_targets)
        self.assertNotIn(overlay_edit, desc_targets)
        self.assertEqual(alert_targets, [])
        self.assertIn(overlay_row.action_title, overlay_row.accessibleDescription())
        self.assertIn("Ctrl+Shift+F9", overlay_row.accessibleDescription())

        # 3. 存在系统热键冲突与校验错误时按 Esc 还原 -> 整行礼貌播报、横幅隐藏、保留输入框冲突描述
        get_announcer().reset()
        vapp.panel.set_hotkey_conflicts(["Ctrl+Alt+P"])
        panel_edit.setFocus()
        panel_edit.setText("X")
        QTest.keyClick(panel_edit, Qt.Key.Key_Return)
        QApplication.processEvents()
        self.assertTrue(banner.isVisible())
        self.assertIn("系统热键冲突", panel_edit.accessibleDescription())
        self.assertIn("[错误]", panel_edit.accessibleDescription())

        with patch("cooppeek.ui.widgets.QAccessible.updateAccessibility") as mock_a11y:
            QTest.keyClick(panel_edit, Qt.Key.Key_Escape)
            QApplication.processEvents()

        self.assertEqual(panel_edit.text(), "Ctrl+Alt+P")
        self.assertFalse(banner.isVisible())
        self.assertIs(vapp.panel.focusWidget(), panel_edit)
        self.assertNotIn("[错误]", panel_edit.accessibleDescription())
        self.assertIn("系统热键冲突", panel_edit.accessibleDescription())
        self.assertIn(panel_row.action_title, panel_edit.accessibleDescription())
        esc_desc_targets = [
            call.args[0].object()
            for call in mock_a11y.call_args_list
            if call.args[0].type() == QAccessible.Event.DescriptionChanged
        ]
        self.assertIn(panel_row, esc_desc_targets)
        self.assertIn(panel_row.action_title, panel_row.accessibleDescription())
        self.assertIn("Ctrl+Alt+P", panel_row.accessibleDescription())

        # 4. 已保存热键为空时还原 -> 礼貌播报包含「未绑定」
        get_announcer().reset()
        share_row = vapp.panel._hotkey_rows["toggle_share"]
        share_row.set_saved_value("")
        share_row.edit.setFocus()
        share_row.edit.setText("Ctrl+Shift+K")
        QApplication.processEvents()
        with patch("cooppeek.ui.widgets.QAccessible.updateAccessibility") as mock_a11y:
            QTest.keyClick(share_row.edit, Qt.Key.Key_Escape)
            QApplication.processEvents()
        unbound_desc_targets = [
            call.args[0].object()
            for call in mock_a11y.call_args_list
            if call.args[0].type() == QAccessible.Event.DescriptionChanged
        ]
        self.assertIn(share_row, unbound_desc_targets)
        self.assertIn("未绑定", share_row.accessibleDescription())

        # 5. 其他控件持有焦点时，程序化调用 set_saved_value() 与 revert() 不得抢占焦点
        panel_edit.setFocus()
        QApplication.processEvents()
        self.assertIs(vapp.panel.focusWidget(), panel_edit)

        overlay_edit.setText("Ctrl+Shift+M")
        QApplication.processEvents()
        self.assertIs(vapp.panel.focusWidget(), panel_edit)
        overlay_row.set_saved_value("Ctrl+Shift+F9")
        QApplication.processEvents()
        self.assertIs(vapp.panel.focusWidget(), panel_edit)

        overlay_edit.setText("Ctrl+Shift+N")
        QApplication.processEvents()
        overlay_row.revert()
        QApplication.processEvents()
        self.assertIs(vapp.panel.focusWidget(), panel_edit)

    def test_viewer_app_dispatch_hotkey_toggle_share_uses_saved_settings(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = []
        cfg["viewer"]["share"] = {
            "source_type": "monitor",
            "monitor": 2,
            "window_hwnd": 0,
            "window_title": "",
            "backend": "dxgi",
            "fps": 60,
            "target_width": 1920,
            "bitrate_kbps": 4500,
        }
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        fake_ch = MagicMock()
        fake_ch.name = "开黑房"
        fake_ch.share_enabled = False
        fake_ch.share_alive = False
        fake_ch.snapshot.return_value = _sample_snapshot()
        fake_ch.set_share.return_value = (True, "")
        vapp.controller.channels = [fake_ch]
        vapp.controller.active_idx = 0

        # 1. 未共享时触发 toggle_share -> 不弹 SharePickerDialog，直接用已保存 share_settings 启动共享
        with patch.object(vapp, "_open_share_picker") as mock_picker:
            vapp._dispatch_hotkey("toggle_share")
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                QApplication.processEvents()
                if fake_ch.set_share.call_count >= 1 and not vapp._share_controller.is_in_flight(
                    fake_ch
                ):
                    break
                time.sleep(0.005)
            mock_picker.assert_not_called()

        fake_ch.set_share_config.assert_called_once_with(dict(vapp.controller.share_settings))
        fake_ch.set_share.assert_called_once_with(True)

        # 2. 已共享时再次触发 toggle_share -> 停止共享
        fake_ch.reset_mock()
        sharing_snap = ChannelSnapshot(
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
            sharing=True,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队",
        )
        fake_ch.snapshot.return_value = sharing_snap
        fake_ch.set_share.return_value = (True, "")
        vapp._dispatch_hotkey("toggle_share")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if fake_ch.set_share.call_count >= 1 and not vapp._share_controller.is_in_flight(
                fake_ch
            ):
                break
            time.sleep(0.005)
        fake_ch.set_share.assert_called_once_with(False)

        # 3. 共享请求在途时忽略重复 toggle_share 热键
        fake_ch.reset_mock()
        with patch.object(vapp._share_controller, "is_in_flight", return_value=True):
            vapp._dispatch_hotkey("toggle_share")
        fake_ch.set_share.assert_not_called()

        # 4. 已保存窗口句柄失效（set_share 返回失败）时通过状态栏汇报错误且不崩溃
        vapp.controller.set_share_settings(
            {"source_type": "window", "window_hwnd": 0, "window_title": "已关闭窗口"}
        )
        fake_ch.reset_mock()
        fake_ch.snapshot.return_value = _sample_snapshot()
        fake_ch.set_share.return_value = (False, "共享窗口已关闭")
        vapp._dispatch_hotkey("toggle_share")
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if fake_ch.set_share.call_count >= 1 and not vapp._share_controller.is_in_flight(
                fake_ch
            ):
                break
            time.sleep(0.005)
        self.assertIn("共享窗口已关闭", vapp.panel._status_bar_label.text())

    def test_share_invite_banner_hide_paths_restore_focus_to_visible_fallback(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.set_channels([_sample_snapshot()], 0)
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        hide_actions = (
            "accept_click",
            "decline_click",
            "escape_key",
            "dismiss_share_invite",
            "clear_share_invites",
        )
        for btn_attr in ("accept_btn", "decline_btn"):
            for action in hide_actions:
                with self.subTest(focused=btn_attr, action=action):
                    accepted: list[str] = []
                    declined: list[str] = []
                    panel.add_share_invite(
                        "inv-1",
                        "小明",
                        "主房",
                        lambda: accepted.append("ok"),
                        lambda: declined.append("no"),
                    )
                    QApplication.processEvents()
                    self.assertTrue(panel.invite_banner.isVisible())

                    btn = getattr(panel.invite_banner, btn_attr)
                    btn.setFocus()
                    QApplication.processEvents()
                    self.assertIs(panel.focusWidget(), btn)

                    if action == "accept_click":
                        panel.invite_banner.accept_btn.click()
                        self.assertEqual(accepted, ["ok"])
                    elif action == "decline_click":
                        panel.invite_banner.decline_btn.click()
                        self.assertEqual(declined, ["no"])
                    elif action == "escape_key":
                        QTest.keyClick(btn, Qt.Key.Key_Escape)
                        self.assertEqual(declined, ["no"])
                    elif action == "dismiss_share_invite":
                        panel.dismiss_share_invite("inv-1")
                    else:
                        panel.clear_share_invites()
                    QApplication.processEvents()

                    self.assertFalse(panel.invite_banner.isVisible())
                    focused = panel.focusWidget()
                    self.assertIsNotNone(focused)
                    assert focused is not None
                    self.assertFalse(panel.invite_banner.isAncestorOf(focused))
                    self.assertTrue(focused.isEnabled())
                    self.assertTrue(focused.isVisibleTo(panel))

        # 焦点不在邀请横幅内时，隐藏横幅不得抢夺外部焦点
        panel._add_btn.setFocus()
        QApplication.processEvents()
        panel.add_share_invite("inv-outside", "小红", "主房", lambda: None, lambda: None)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._add_btn)
        panel.clear_share_invites()
        QApplication.processEvents()
        self.assertFalse(panel.invite_banner.isVisible())
        self.assertIs(panel.focusWidget(), panel._add_btn)

    def test_share_invite_banner_prompt_and_key_behavior_parity(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.set_channels([_sample_snapshot()], 0)
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        cases = (
            ("accept_btn", Qt.Key.Key_Return, "accept"),
            ("accept_btn", Qt.Key.Key_Enter, "accept"),
            ("accept_btn", Qt.Key.Key_Space, "accept"),
            ("accept_btn", Qt.Key.Key_Escape, "decline"),
            ("decline_btn", Qt.Key.Key_Return, "decline"),
            ("decline_btn", Qt.Key.Key_Enter, "decline"),
            ("decline_btn", Qt.Key.Key_Space, "decline"),
            ("decline_btn", Qt.Key.Key_Escape, "decline"),
        )
        for btn_attr, key, expected in cases:
            with self.subTest(button=btn_attr, key=key, expected=expected):
                events: list[str] = []
                panel.add_share_invite(
                    "inv-key",
                    "小明",
                    "主房",
                    lambda: events.append("accept"),
                    lambda: events.append("decline"),
                )
                QApplication.processEvents()
                prompt = panel.invite_banner._body_lbl.text()
                self.assertNotIn("Enter 确认", prompt)
                self.assertIn("Enter/Space", prompt)
                self.assertIn("Esc 婉拒", prompt)

                btn = getattr(panel.invite_banner, btn_attr)
                btn.setFocus()
                QApplication.processEvents()
                self.assertIs(panel.focusWidget(), btn)

                QTest.keyClick(btn, key)
                QApplication.processEvents()
                self.assertEqual(events, [expected])
                self.assertFalse(panel.invite_banner.isVisible())

        # Esc 仅在焦点位于 ShareInviteBanner 内部时生效，窗口其他控件按 Esc 不得关闭邀请横幅
        declined: list[str] = []
        panel.add_share_invite(
            "inv-scope",
            "小红",
            "主房",
            lambda: None,
            lambda: declined.append("decline"),
        )
        QApplication.processEvents()
        panel._add_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._add_btn)
        QTest.keyClick(panel._add_btn, Qt.Key.Key_Escape)
        QApplication.processEvents()
        self.assertTrue(panel.invite_banner.isVisible())
        self.assertEqual(declined, [])

    def test_all_inline_banners_restore_focus_via_shared_base_when_hidden(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.set_channels([_sample_snapshot()], 0)
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        # 1. AuthBanner / KickBanner / TlsTrustBanner / ReconnectBanner 直接隐藏时均由基类恢复焦点
        banner_cases = (
            (
                panel.auth_banner,
                lambda: panel.auth_banner.show_auth("主房", "需要登录"),
                lambda: panel.auth_banner.retry_btn,
                lambda: panel.auth_banner.hide_banner(),
            ),
            (
                panel.kick_banner,
                lambda: panel.kick_banner.show_kicked("主房", "已被移出"),
                lambda: panel.kick_banner.reconnect_btn,
                lambda: panel.kick_banner.hide_banner(),
            ),
            (
                panel.tls_banner,
                lambda: panel.tls_banner.show_tls_blocked("主房", "tofu_rejected"),
                lambda: panel.tls_banner.action_btn,
                lambda: panel.tls_banner.hide_banner(),
            ),
            (
                panel.reconnect_banner,
                lambda: panel.reconnect_banner.show_disconnect("主房", "网络中断", 5),
                lambda: panel.reconnect_banner.reconnect_btn,
                lambda: panel.reconnect_banner.hide_banner(),
            ),
        )
        for banner, show_fn, focus_fn, hide_fn in banner_cases:
            with self.subTest(banner=type(banner).__name__):
                show_fn()
                QApplication.processEvents()
                target_child = focus_fn()
                target_child.setFocus()
                QApplication.processEvents()
                self.assertIs(panel.focusWidget(), target_child)

                hide_fn()
                QApplication.processEvents()
                self.assertFalse(banner.isVisible())
                focused = panel.focusWidget()
                self.assertIsNotNone(focused)
                assert focused is not None
                self.assertFalse(banner.isAncestorOf(focused))
                self.assertTrue(focused.isEnabled())
                self.assertTrue(focused.isVisibleTo(panel))

        # 2. HotkeyConflictBanner 子控件获焦时清空冲突同样通过基类恢复焦点
        child_btn = QPushButton("临时按钮", panel.hotkey_banner)
        panel.hotkey_banner._lay.addWidget(child_btn)
        panel.set_hotkey_conflicts(["Ctrl+Shift+P"])
        QApplication.processEvents()
        self.assertTrue(panel.hotkey_banner.isVisible())
        child_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), child_btn)

        panel.set_hotkey_conflicts([])
        QApplication.processEvents()
        self.assertFalse(panel.hotkey_banner.isVisible())
        focused = panel.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertIsNot(focused, child_btn)
        self.assertFalse(panel.hotkey_banner.isAncestorOf(focused))
        self.assertTrue(focused.isEnabled())

        # 3. 横幅间切换（ReconnectBanner -> AuthBanner）保留显式目标焦点（auth_banner.retry_btn）
        disconnected_snap = ChannelSnapshot(
            name="主房",
            addr="127.0.0.1:5700",
            status="disconnected",
            auth_msg="",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队",
            disconnect_reason="网络断开",
        )
        auth_snap = ChannelSnapshot(
            name="主房",
            addr="127.0.0.1:5700",
            status="auth",
            auth_msg="需要重新登录",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="小队",
            auth_pending=True,
        )
        panel.set_channels([disconnected_snap], 0)
        QApplication.processEvents()
        panel.reconnect_banner.reconnect_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel.reconnect_banner.reconnect_btn)

        panel.set_channels([auth_snap], 0)
        QApplication.processEvents()
        self.assertFalse(panel.reconnect_banner.isVisible())
        self.assertTrue(panel.auth_banner.isVisible())
        self.assertIs(panel.focusWidget(), panel.auth_banner.retry_btn)

    def test_hotkey_conflict_banner_clear_announces_once_and_resets_accessible_name(self) -> None:
        get_announcer().reset()
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        captured: list[tuple[object, QAccessible.Event, str]] = []

        def _capture(ev: QAccessibleEvent) -> None:
            obj = ev.object()
            desc = obj.accessibleDescription() if hasattr(obj, "accessibleDescription") else ""
            captured.append((obj, ev.type(), desc))

        def _banner_events() -> list[tuple[QAccessible.Event, str]]:
            return [
                (ev, desc)
                for obj, ev, desc in captured
                if obj is panel.hotkey_banner
                and ev in (QAccessible.Event.DescriptionChanged, QAccessible.Event.Alert)
            ]

        with patch.object(QAccessible, "updateAccessibility", side_effect=_capture):
            # 1. 初始无冲突时调用 set_conflicts([]) 不播报
            panel.hotkey_banner.set_conflicts([])
            self.assertEqual(_banner_events(), [])

            # 2. 报告热键冲突：显示横幅并发出一次 polite 播报
            panel.hotkey_banner.set_conflicts(["Ctrl+Shift+P"])
            QApplication.processEvents()
            self.assertTrue(panel.hotkey_banner.isVisible())
            self.assertIn("Ctrl+Shift+P", panel.hotkey_banner.accessibleName())
            show_events = _banner_events()
            self.assertEqual(len(show_events), 1)
            self.assertEqual(show_events[0][0], QAccessible.Event.DescriptionChanged)

            # 3. 清除冲突：重置 accessibleName、隐藏并发出一次 polite 关闭播报
            captured.clear()
            panel.hotkey_banner.set_conflicts([])
            QApplication.processEvents()
            self.assertFalse(panel.hotkey_banner.isVisible())
            self.assertEqual(panel.hotkey_banner.accessibleName(), "全局热键冲突提示")
            clear_events = _banner_events()
            self.assertEqual(len(clear_events), 1)
            self.assertEqual(clear_events[0][0], QAccessible.Event.DescriptionChanged)
            self.assertIn("已关闭", clear_events[0][1])

            # 4. 重复调用 set_conflicts([]) 不再发出额外播报
            captured.clear()
            panel.hotkey_banner.set_conflicts([])
            panel.hotkey_banner.set_conflicts([])
            self.assertEqual(_banner_events(), [])


if __name__ == "__main__":
    unittest.main()
