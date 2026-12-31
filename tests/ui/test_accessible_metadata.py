# -*- coding: utf-8 -*-
"""共享控件与辅助窗口的无障碍元数据及状态播报单元测试（QT_QPA_PLATFORM=offscreen）。"""

from __future__ import annotations

import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent, QColor, QImage
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QWidget

from cooppeek.protocol.messages import RoomMember
from cooppeek.ui.dialogs import LoginDialog
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import (
    AccessibilityAnnouncer,
    InlineNoticeBanner,
    MemberRow,
    ValidationBanner,
    VideoCanvas,
    bind_accessible_label,
    get_announcer,
)


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


@contextmanager
def _capture_a11y_events() -> Iterator[list[tuple[object, QAccessible.Event]]]:
    events: list[tuple[object, QAccessible.Event]] = []

    def _record(ev: QAccessibleEvent) -> None:
        events.append((ev.object(), ev.type()))

    with patch.object(QAccessible, "updateAccessibility", side_effect=_record):
        yield events


class TestAccessibleMetadata(unittest.TestCase):
    def setUp(self) -> None:
        get_announcer().reset()

    def test_video_canvas_accessibility_and_zero_steady_state_events(self) -> None:
        clock_now = [0.0]
        ann = AccessibilityAnnouncer(min_interval_s=1.0, clock=lambda: clock_now[0])
        canvas = VideoCanvas(
            placeholder="等待队友共享",
            keep_aspect=True,
            accessible_name="自定义画布",
            announcer=ann,
        )
        self.addCleanup(canvas.close)

        self.assertEqual(canvas.accessibleName(), "自定义画布")
        self.assertEqual(canvas.accessibleDescription(), "等待队友共享")

        frame_a = np.zeros((90, 160, 3), dtype=np.uint8)
        frame_b = np.zeros((180, 320, 3), dtype=np.uint8)

        with _capture_a11y_events() as events:
            # 1. 占位 -> 实时画面：更新描述并温和播报 1 次
            self.assertTrue(canvas.set_frame(frame_a))
            self.assertEqual(canvas.accessibleName(), "自定义画布")
            self.assertEqual(canvas.accessibleDescription(), "实时画面 160x90")
            self.assertEqual(events, [(canvas, QAccessible.Event.DescriptionChanged)])

            # 2. 60fps 稳态同尺寸连续帧：零额外无障碍事件、零 _sync_live_accessibility 调用
            events.clear()
            with patch.object(
                canvas, "_sync_live_accessibility", wraps=canvas._sync_live_accessibility
            ) as spy_sync:
                for _ in range(10):
                    self.assertTrue(canvas.set_frame(frame_a))
                spy_sync.assert_not_called()
            self.assertEqual(events, [])

            # 3. 实时态分辨率变化：同步新分辨率描述，但不额外刷屏播报
            clock_now[0] += 2.0
            self.assertTrue(canvas.set_frame(frame_b))
            self.assertEqual(canvas.accessibleDescription(), "实时画面 320x180")
            self.assertEqual(events, [])

            # 4. 实时 -> 占位：更新描述并温和播报；重复同占位文案不重复播报
            clock_now[0] += 2.0
            canvas.set_placeholder("连接已断开")
            self.assertEqual(canvas.accessibleDescription(), "连接已断开")
            self.assertEqual(events, [(canvas, QAccessible.Event.DescriptionChanged)])

            events.clear()
            clock_now[0] += 2.0
            canvas.set_placeholder("连接已断开")
            self.assertEqual(events, [])

            # 5. 占位文字变化：播报新占位文字
            canvas.set_placeholder("正在重连…")
            self.assertEqual(canvas.accessibleDescription(), "正在重连…")
            self.assertEqual(events, [(canvas, QAccessible.Event.DescriptionChanged)])

            # 6. set_image 占位 -> 实时播报 1 次，稳态零事件
            events.clear()
            clock_now[0] += 2.0
            img = QImage(64, 36, QImage.Format.Format_BGR888)
            img.fill(QColor(10, 20, 30))
            self.assertTrue(canvas.set_image(img))
            self.assertEqual(canvas.accessibleDescription(), "实时画面 64x36")
            self.assertEqual(events, [(canvas, QAccessible.Event.DescriptionChanged)])

            events.clear()
            with patch.object(
                canvas, "_sync_live_accessibility", wraps=canvas._sync_live_accessibility
            ) as spy_sync:
                for _ in range(5):
                    self.assertTrue(canvas.set_image(img))
                spy_sync.assert_not_called()
            self.assertEqual(events, [])

    def test_viewer_panel_and_overlay_canvas_have_distinct_accessible_names(self) -> None:
        panel = ViewerPanelWindow()
        ov = OverlayWindow("等待画面…")
        self.addCleanup(panel.close)
        self.addCleanup(ov.close)

        self.assertTrue(bool(panel.preview_canvas.accessibleName()))
        self.assertTrue(bool(ov.canvas.accessibleName()))
        self.assertNotEqual(panel.preview_canvas.accessibleName(), ov.canvas.accessibleName())

    def test_member_row_accessible_names_and_viewer_panel_rows(self) -> None:
        row = MemberRow(
            "peer:1",
            "小明",
            "online",
            "正在共享屏幕",
            action_text="观看",
            on_action=lambda _mid: None,
        )
        self.addCleanup(row.close)

        self.assertIn("小明", row.accessibleName())
        self.assertIn("正在共享屏幕", row.accessibleName())
        self.assertIsNotNone(row.action_btn)
        assert row.action_btn is not None
        self.assertEqual(row.action_btn.text(), "观看")
        self.assertEqual(row.action_btn.accessibleName(), "观看 小明")

        # 支持 action_accessible_name 显式覆盖
        custom_row = MemberRow(
            "peer:2",
            "小红",
            "online",
            "观看 房主",
            action_text="请他共享",
            on_action=lambda _mid: None,
            action_accessible_name="邀请队友小红开启屏幕共享",
        )
        self.addCleanup(custom_row.close)
        self.assertIsNotNone(custom_row.action_btn)
        assert custom_row.action_btn is not None
        self.assertEqual(custom_row.action_btn.text(), "请他共享")
        self.assertEqual(custom_row.action_btn.accessibleName(), "邀请队友小红开启屏幕共享")

        custom_row.set_action_state(
            "已邀请…", enabled=False, action_accessible_name="已向小红发送共享邀请"
        )
        self.assertEqual(custom_row.action_btn.text(), "已邀请…")
        self.assertEqual(custom_row.action_btn.accessibleName(), "已向小红发送共享邀请")

        # ViewerPanelWindow.set_room 创建的 MemberRow 按钮应保持短视觉文案并带队友名无障碍名
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.set_room(
            "开黑小队",
            [
                RoomMember(
                    id="peer:a",
                    name="小明",
                    addr="10.0.0.2",
                    sharing=True,
                    watching="local",
                    stale=False,
                ),
                RoomMember(
                    id="peer:b",
                    name="小红",
                    addr="10.0.0.3",
                    sharing=False,
                    watching="local",
                    stale=False,
                ),
            ],
            "local",
        )
        row_a = panel._member_rows["peer:a"]
        row_b = panel._member_rows["peer:b"]
        self.assertIsNotNone(row_a.action_btn)
        self.assertIsNotNone(row_b.action_btn)
        assert row_a.action_btn is not None and row_b.action_btn is not None
        self.assertEqual(row_a.action_btn.text(), "观看")
        self.assertIn("小明", row_a.action_btn.accessibleName())
        self.assertIn("观看", row_a.action_btn.accessibleName())
        self.assertEqual(row_b.action_btn.text(), "请他共享")
        self.assertIn("小红", row_b.action_btn.accessibleName())
        self.assertIn("请他共享", row_b.action_btn.accessibleName())
        self.assertIn("小明", row_a.accessibleName())
        self.assertIn("小红", row_b.accessibleName())

    def test_validation_banner_restores_target_accessible_description(self) -> None:
        host = QWidget()
        self.addCleanup(host.close)
        field_a = QLineEdit(host)
        field_b = QLineEdit(host)
        bind_accessible_label("字段A", field_a, description="请输入字段A说明", parent=host)
        bind_accessible_label("字段B", field_b, description="请输入字段B说明", parent=host)

        banner = ValidationBanner(host)

        # 1. show_error -> clear_message 恢复原描述（含同一字段连续两次报错）
        banner.show_error("格式不对", target=field_a, focus_target=False, announce=False)
        self.assertEqual(field_a.accessibleDescription(), "[错误] 格式不对")
        banner.show_error("长度不足", target=field_a, focus_target=False, announce=False)
        self.assertEqual(field_a.accessibleDescription(), "[错误] 长度不足")
        banner.clear_message()
        self.assertEqual(field_a.accessibleDescription(), "请输入字段A说明")

        # 2. show_error 从 field_a 切换到 field_b：先恢复 field_a，再写入 field_b
        banner.show_error("A不能为空", target=field_a, focus_target=False, announce=False)
        self.assertEqual(field_a.accessibleDescription(), "[错误] A不能为空")
        banner.show_error("B不能为空", target=field_b, focus_target=False, announce=False)
        self.assertEqual(field_a.accessibleDescription(), "请输入字段A说明")
        self.assertEqual(field_b.accessibleDescription(), "[错误] B不能为空")

        # 3. show_success 恢复 field_b 原描述
        banner.show_success("校验通过", announce=False)
        self.assertEqual(field_b.accessibleDescription(), "请输入字段B说明")

        # 4. LoginDialog 集成验证：bind_accessible_label 描述在清除错误后完整保留
        dlg = LoginDialog("房1", "127.0.0.1:5700")
        self.addCleanup(dlg.close)
        orig_user_desc = dlg._login_user.accessibleDescription()
        self.assertTrue(bool(orig_user_desc))
        dlg._err.show_error("用户名不能为空", target=dlg._login_user, focus_target=False)
        self.assertIn("[错误]", dlg._login_user.accessibleDescription())
        dlg._err.clear_message()
        self.assertEqual(dlg._login_user.accessibleDescription(), orig_user_desc)

    def test_overlay_window_accessible_names_and_non_focus_stealing_announcements(self) -> None:
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(host.close)
        focus_input = QLineEdit(host)
        host.show()
        focus_input.setFocus()
        QApplication.processEvents()

        ov = OverlayWindow(
            "等待画面…",
            on_toggle_panel=lambda: None,
            on_next_source=lambda: None,
            on_toggle_click_through=lambda: None,
            on_toggle_visible=lambda: None,
            on_open_stage=lambda: None,
            on_toggle_stage_fullscreen=lambda: None,
            on_toggle_mute=lambda: None,
        )
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)

        self.assertTrue(bool(ov.accessibleName()))
        self.assertTrue(bool(ov.canvas.accessibleName()))
        self.assertTrue(bool(ov.status_label.accessibleName()))

        btns = ov._quick_box.findChildren(QPushButton)
        self.assertEqual(len(btns), 7)
        for btn in btns:
            self.assertLessEqual(len(btn.text()), 2)
            self.assertTrue(bool(btn.accessibleName()))
            self.assertGreater(len(btn.accessibleName()), len(btn.text()))
            # WCAG 2.2 SC 2.5.3 (G208)：无障碍名称必须以可见标签为前缀
            self.assertTrue(
                btn.accessibleName().startswith(btn.text()),
                "快捷按钮无障碍名称未以可见文本开头: text=%r, acc=%r"
                % (btn.text(), btn.accessibleName()),
            )
        self.assertTrue(ov._overflow_btn.accessibleName().startswith(ov._overflow_btn.text()))

        self.assertIsNotNone(ov._mute_btn)
        assert ov._mute_btn is not None
        self.assertEqual(ov._mute_btn.accessibleName(), "静音，点击静音")

        with _capture_a11y_events() as events:
            # 静音状态切换必须同步可见文本、无障碍名称并派发 NameChanged
            ov.set_audio_muted(True)
            self.assertEqual(ov._mute_btn.text(), "已静音")
            self.assertEqual(ov._mute_btn.accessibleName(), "已静音，点击恢复伴音")
            self.assertTrue(ov._mute_btn.accessibleName().startswith(ov._mute_btn.text()))
            self.assertIn((ov._mute_btn, QAccessible.Event.NameChanged), events)

            events.clear()
            ov.set_audio_muted(False)
            self.assertEqual(ov._mute_btn.text(), "静音")
            self.assertEqual(ov._mute_btn.accessibleName(), "静音，点击静音")
            self.assertTrue(ov._mute_btn.accessibleName().startswith(ov._mute_btn.text()))
            self.assertIn((ov._mute_btn, QAccessible.Event.NameChanged), events)

            events.clear()
            ov.show_text("重连中…")
            self.assertIn((ov, QAccessible.Event.DescriptionChanged), events)
            self.assertIn((ov.canvas, QAccessible.Event.DescriptionChanged), events)

            # 相同文本不重复播报
            events.clear()
            ov.show_text("重连中…")
            self.assertEqual(events, [])

            # announce=False 仅同步显示文本与无障碍描述，不触发读屏播报
            events.clear()
            ov.update_status("59 fps · 18 ms", "H.264", announce=False)
            self.assertEqual(ov.status_label.text(), "59 fps · 18 ms")
            self.assertEqual(ov.status_label.accessibleDescription(), "59 fps · 18 ms")
            self.assertEqual([ev for ev in events if ev[0] is ov.status_label], [])

            ov.update_status("60 fps · 14 ms", "H.264")
            self.assertIn((ov.status_label, QAccessible.Event.DescriptionChanged), events)

            # 相同状态文本不重复播报
            events.clear()
            ov.update_status("60 fps · 14 ms", "H.264")
            self.assertEqual(events, [])

        # 不得破坏非抢焦点标志，也不得从已有输入框抢走焦点
        self.assertTrue(ov.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertTrue(bool(ov.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))
        self.assertIs(host.focusWidget(), focus_input)

    def test_splash_window_accessible_names_and_status_announcements(self) -> None:
        sp = SplashWindow("正在初始化…")
        sp.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(sp.finish)

        self.assertTrue(bool(sp.accessibleName()))
        self.assertTrue(bool(sp._brand_card.accessibleName()))
        self.assertTrue(bool(sp._brand_card.accessibleDescription()))
        self.assertTrue(bool(sp._status.accessibleName()))
        self.assertEqual(sp._status.accessibleDescription(), "正在初始化…")

        with _capture_a11y_events() as events:
            # 相同状态不重复播报
            sp.set_status("正在初始化…")
            self.assertEqual(events, [])

            # 状态变化温和播报
            sp.set_status("正在加载解码器…")
            self.assertEqual(sp._status.text(), "正在加载解码器…")
            self.assertIn((sp._status, QAccessible.Event.DescriptionChanged), events)

            # 再次设置相同文本不重复播报
            events.clear()
            sp.set_status("正在加载解码器…")
            self.assertEqual(events, [])

    def test_inline_notice_banner_accessible_name_dedup_and_non_focus_stealing(self) -> None:
        clock_now = [0.0]
        ann = AccessibilityAnnouncer(min_interval_s=1.0, clock=lambda: clock_now[0])
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(host.close)
        focus_input = QLineEdit(host)
        banner = InlineNoticeBanner(
            role="warning-banner",
            accessible_name="测试内联提示",
            badge_text="提示",
            badge_tone="busy",
            title="状态变更",
            parent=host,
            announcer=ann,
        )
        host.show()
        focus_input.setFocus()
        QApplication.processEvents()

        self.assertTrue(banner.isHidden())
        self.assertEqual(banner.accessibleName(), "测试内联提示")

        with _capture_a11y_events() as events:
            # 1. 首次显示温和提示：更新 accessibleName 并仅播报 1 次 DescriptionChanged
            banner.set_message("请先启动隧道", urgency="polite")
            self.assertFalse(banner.isHidden())
            self.assertEqual(banner.message_text(), "请先启动隧道")
            self.assertEqual(banner.accessibleName(), "测试内联提示：请先启动隧道")
            self.assertEqual(events, [(banner, QAccessible.Event.DescriptionChanged)])
            self.assertIs(host.focusWidget(), focus_input)

            # 2. 即使时间超过 announcer 去重窗口，重复同文本仍零事件
            events.clear()
            clock_now[0] += 5.0
            banner.set_message("请先启动隧道", urgency="polite")
            self.assertEqual(events, [])

            # 3. 切换为 assertive 告警文案：仅播报 1 次 Alert，不抢占焦点
            banner.set_message("端口冲突，无法转发", urgency="assertive")
            self.assertEqual(banner.accessibleName(), "测试内联提示：端口冲突，无法转发")
            self.assertEqual(events, [(banner, QAccessible.Event.Alert)])
            self.assertIs(host.focusWidget(), focus_input)

            # 4. announce=False 仅更新文本不触发播报
            events.clear()
            banner.set_message("静默更新文案", urgency="polite", announce=False)
            self.assertEqual(banner.message_text(), "静默更新文案")
            self.assertEqual(events, [])

            # 5. clear() 隐藏横幅并恢复基础 accessibleName
            banner.clear()
            self.assertTrue(banner.isHidden())
            self.assertEqual(banner.message_text(), "")
            self.assertEqual(banner.accessibleName(), "测试内联提示")
            self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
