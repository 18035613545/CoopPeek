# -*- coding: utf-8 -*-
"""异步共享状态控制器、多频道共享健康巡检、统一邀请通知管理与成员邀请冷却回归测试。"""

from __future__ import annotations

import copy
import json
import socket
import threading
import time
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent
from PySide6.QtWidgets import QApplication

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.messages import RoomMember
from cooppeek.ui.share_controller import ShareInviteManager
from cooppeek.ui.share_picker import ShareSelection
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import get_announcer
from cooppeek.viewer.channel import ChannelSnapshot


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


def _pump_until(pred: Any, timeout: float = 3.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.005)
    QApplication.processEvents()
    return bool(pred())


def _make_snap(name: str, addr: str, *, sharing: bool = False) -> ChannelSnapshot:
    return ChannelSnapshot(
        name=name,
        addr=addr,
        status="receiving",
        auth_msg="",
        fps=60.0,
        latency_ms=12.0,
        latency_p50=11.0,
        latency_p95=18.0,
        video_mode=True,
        codec_name="H.264",
        watch_source="local",
        sharing=sharing,
        backlog_ms=0.0,
        drop_pct=0.0,
        room_name="小队",
    )


class TestShareControllerAndInvites(unittest.TestCase):
    def setUp(self) -> None:
        get_announcer().reset()

    def _make_viewer_app(self, channels: list[dict[str, Any]]) -> ViewerApp:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = channels
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)
        return vapp

    def test_telemetry_ticks_on_idle_and_healthy_channels_emit_zero_errors(self) -> None:
        vapp = self._make_viewer_app(
            [
                {"name": "主房", "addr": "127.0.0.1:5701"},
                {"name": "二房", "addr": "127.0.0.1:5702"},
            ]
        )
        ch0, ch1 = vapp.controller.channels
        # ch0 空闲未共享，ch1 正在健康共享
        healthy_sess = MagicMock()
        healthy_sess.alive = True
        healthy_sess.exit_reason = ""
        ch1._share = healthy_sess
        ch1.share_enabled = True

        vapp.panel.set_status("就绪", error=False)
        alerts: list[QAccessible.Event] = []

        def _capture(ev: QAccessibleEvent) -> None:
            if ev.type() == QAccessible.Event.Alert:
                alerts.append(ev.type())

        with (
            patch.object(vapp.panel, "set_status", wraps=vapp.panel.set_status) as spy_status,
            patch.object(QAccessible, "updateAccessibility", side_effect=_capture),
        ):
            # 模拟连续 10 次 500ms 遥测（覆盖 5 秒稳态运行）
            for _ in range(10):
                vapp._on_telemetry_tick()
                self.assertTrue(_pump_until(lambda: "share_health" not in vapp._in_flight_actions))

            error_calls = [c for c in spy_status.call_args_list if c.kwargs.get("error") is True]
            self.assertEqual(error_calls, [])
            self.assertEqual(alerts, [])
            self.assertFalse(vapp.panel._status_bar_label.is_error())

    def test_share_health_polls_all_channels_and_only_resets_active_button(self) -> None:
        vapp = self._make_viewer_app(
            [
                {"name": "主房", "addr": "127.0.0.1:5701"},
                {"name": "二房", "addr": "127.0.0.1:5702"},
            ]
        )
        ch0, ch1 = vapp.controller.channels

        # ch0（活跃）健康共享，ch1（后台）意外崩溃
        live_sess = MagicMock()
        live_sess.alive = True
        live_sess.exit_reason = ""
        ch0._share = live_sess
        ch0.share_enabled = True
        vapp.panel.set_share_state(True)

        crashed_bg = MagicMock()
        crashed_bg.alive = False
        crashed_bg.exit_reason = "编码器驱动重置"
        ch1._share = crashed_bg
        ch1.share_enabled = True

        vapp._on_telemetry_tick()
        self.assertTrue(_pump_until(lambda: vapp.panel._status_bar_label.is_error()))
        self.assertIn("编码器驱动重置", vapp.panel._status_bar_label.text())
        self.assertIn("二房", vapp.panel._status_bar_label.text())
        # 后台频道崩溃不得重置当前活跃频道的共享按钮
        self.assertTrue(vapp.panel._share_enabled)
        self.assertFalse(ch1.share_enabled)

        # 随后活跃频道 ch0 也意外崩溃：展示精确原因并重置共享按钮
        crashed_active = MagicMock()
        crashed_active.alive = False
        crashed_active.exit_reason = "DXGI 采集会话丢失"
        ch0._share = crashed_active
        ch0.share_enabled = True

        vapp._on_telemetry_tick()
        self.assertTrue(
            _pump_until(lambda: "DXGI 采集会话丢失" in vapp.panel._status_bar_label.text())
        )
        self.assertFalse(vapp.panel._share_enabled)
        self.assertTrue(vapp.panel._status_bar_label.is_error())

    def test_toggle_share_with_multiview_false_returns_under_50ms_and_surfaces_timeout(
        self,
    ) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        active = vapp.controller.active_channel
        assert active is not None
        c_sock, s_sock = socket.socketpair()
        self.addCleanup(c_sock.close)
        self.addCleanup(s_sock.close)
        active._active_sock = c_sock
        active.status = "receiving"
        active.multiview = False
        active._cap_event.clear()

        # 真实调用 Channel.set_share（内部等待 _cap_event.wait(timeout=2.0)），验证主线程不阻塞
        with patch.object(
            vapp,
            "_open_share_picker",
            return_value=ShareSelection(source_type="monitor", monitor=1),
        ):
            t0 = time.perf_counter()
            vapp._on_toggle_share(True)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0, "主线程被阻塞 %.2fms（应 < 50ms）" % elapsed_ms)

        # 立即进入待确认状态并禁用按钮防止重复点击
        self.assertTrue(vapp.panel._share_pending)
        self.assertFalse(vapp.panel._share_btn.isEnabled())
        self.assertIn("正在开启共享", vapp.panel._share_btn.text())

        # 等待 2s 超时结束，状态栏显示真实失败原因且按钮恢复可点击的未共享态
        self.assertTrue(
            _pump_until(lambda: not vapp._share_controller.has_in_flight(), timeout=4.0),
            "异步共享超时结果未回投主线程",
        )
        self.assertFalse(vapp.panel._share_pending)
        self.assertFalse(vapp.panel._share_enabled)
        self.assertTrue(vapp.panel._share_btn.isEnabled())
        self.assertTrue(vapp.panel._status_bar_label.is_error())
        self.assertIn("服务端未确认支持多人共享", vapp.panel._status_bar_label.text())

    def test_stale_async_share_result_ignored_after_channel_switch(self) -> None:
        vapp = self._make_viewer_app(
            [
                {"name": "主房", "addr": "127.0.0.1:5701"},
                {"name": "二房", "addr": "127.0.0.1:5702"},
            ]
        )
        ch0, ch1 = vapp.controller.channels
        ch0.status = "receiving"
        ch1.status = "receiving"
        started = threading.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)

        def _slow_share(_enabled: bool) -> tuple[bool, str]:
            started.set()
            gate.wait(timeout=1.5)
            ch0.share_enabled = True
            return True, "已开始共享屏幕"

        ch0.set_share = _slow_share  # type: ignore[method-assign]
        with patch.object(
            vapp,
            "_open_share_picker",
            return_value=ShareSelection(source_type="monitor", monitor=1),
        ):
            vapp._on_toggle_share(True)
        self.assertTrue(started.wait(timeout=1.0))
        self.assertTrue(vapp.panel._share_pending)

        # 切换到频道 1（未共享）：按钮应立即同步到频道 1 的非共享、非待定态
        vapp._on_select_channel(1)
        self.assertFalse(vapp.panel._share_pending)
        self.assertFalse(vapp.panel._share_enabled)
        self.assertTrue(vapp.panel._share_btn.isEnabled())
        self.assertIn("二房", vapp.panel._status_bar_label.text())

        # 放行频道 0 的滞后结果：不得污染频道 1 的共享按钮或状态栏
        gate.set()
        self.assertTrue(_pump_until(lambda: not vapp._share_controller.has_in_flight()))
        self.assertFalse(vapp.panel._share_enabled)
        self.assertFalse(vapp.panel._share_pending)
        self.assertIn("二房", vapp.panel._status_bar_label.text())

        # 额外验证过期 request_id 同样会被忽略
        vapp._on_share_result(ch1, 999999, True, "过期结果")
        self.assertFalse(vapp.panel._share_enabled)

    def test_invite_manager_dedup_suppression_stacking_cap_and_auto_dismiss(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        panel.show()
        self.addCleanup(panel.close)

        accepted: list[tuple[object, str]] = []
        declined: list[tuple[object, str]] = []
        self.assertEqual(ShareInviteManager.DEFAULT_TTL_MS, 15_000)
        mgr = ShareInviteManager(
            panel,
            on_accept=lambda ch, req: accepted.append((ch, req)),
            on_decline=lambda ch, req: declined.append((ch, req)),
            ttl_ms=120,
        )
        self.addCleanup(mgr.clear)

        def _make_ch(name: str, *, sharing: bool = False) -> MagicMock:
            ch = MagicMock()
            ch.name = name
            ch.share_enabled = sharing
            ch.share_alive = sharing
            return ch

        ch_a = _make_ch("主房")
        ch_b = _make_ch("二房")
        ch_c = _make_ch("三房")
        ch_d = _make_ch("四房")

        # 1) 目标频道已在共享时静默抑制邀请
        ch_sharing = _make_ch("已在共享房", sharing=True)
        self.assertFalse(mgr.push_invite(ch_sharing, "队友X"))
        self.assertEqual(len(mgr.visible_toasts()), 0)
        self.assertEqual(panel.invite_banner.pending_count(), 0)

        # 2) 同 (channel, requester) 重复邀请去重为 1 条 Toast + 1 条横幅，并刷新计时器
        self.assertTrue(mgr.push_invite(ch_a, "小明"))
        self.assertFalse(mgr.push_invite(ch_a, "小明"))
        self.assertEqual(len(mgr.visible_toasts()), 1)
        self.assertEqual(panel.invite_banner.pending_count(), 1)

        # 3) 发送第 2、3 条不同频道邀请：3 条 Toast 纵向不重叠堆叠，均保持不抢焦点与关闭即释放标志
        self.assertTrue(mgr.push_invite(ch_b, "小红"))
        self.assertTrue(mgr.push_invite(ch_c, "小刚"))
        toasts = mgr.visible_toasts()
        self.assertEqual(len(toasts), 3)
        self.assertEqual(panel.invite_banner.pending_count(), 3)
        for toast in toasts:
            self.assertTrue(toast.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
            self.assertTrue(toast.testAttribute(Qt.WidgetAttribute.WA_DeleteOnClose))
            self.assertTrue(bool(toast.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus))

        # 校验三条 Toast 位于右上角且纵向坐标严格互不重叠（自上而下依次递增）
        y0, h0 = toasts[0].y(), max(toasts[0].height(), toasts[0].sizeHint().height())
        y1, h1 = toasts[1].y(), max(toasts[1].height(), toasts[1].sizeHint().height())
        y2 = toasts[2].y()
        self.assertLessEqual(y0 + h0, y1)
        self.assertLessEqual(y1 + h1, y2)

        # 4) 第 4 条不同频道邀请到达时淘汰最旧项，可见浮窗与横幅均保持上限 3 且重排不重叠
        self.assertTrue(mgr.push_invite(ch_d, "小李"))
        self.assertEqual(len(mgr.visible_toasts()), 3)
        self.assertEqual(panel.invite_banner.pending_count(), 3)

        # 5) 120ms 自动隐藏：仅关闭悬浮 Toast，控制台横幅与待处理计数保持可见可操作（WCAG 2.2 SC 2.2.1）
        self.assertTrue(
            _pump_until(lambda: len(mgr.visible_toasts()) == 0, timeout=1.5),
            "过期定时器未自动隐藏悬浮 Toast",
        )
        self.assertEqual(mgr.pending_count(), 3)
        self.assertEqual(panel.invite_banner.pending_count(), 3)
        self.assertTrue(panel.invite_banner.isVisible())
        self.assertEqual(accepted, [])
        self.assertEqual(declined, [])

        # 6) Toast 自动隐藏后，重复推送相同 (channel, requester) 重新展示 Toast，且不重复增加横幅条目
        self.assertFalse(mgr.push_invite(ch_b, "小红"))
        self.assertEqual(len(mgr.visible_toasts()), 1)
        self.assertEqual(mgr.pending_count(), 3)
        self.assertEqual(panel.invite_banner.pending_count(), 3)
        self.assertTrue(
            _pump_until(lambda: len(mgr.visible_toasts()) == 0, timeout=1.5),
            "重复邀请重新展示的 Toast 未再次按 ttl_ms 自动隐藏",
        )
        self.assertEqual(mgr.pending_count(), 3)
        self.assertTrue(panel.invite_banner.isVisible())

        # 7) Toast 隐藏后在横幅上显式接受/婉拒：回调各触发一次并移除对应条目，且不会重弹其他已隐藏 Toast
        panel.invite_banner.accept_btn.click()
        QApplication.processEvents()
        self.assertEqual(accepted, [(ch_b, "小红")])
        self.assertEqual(mgr.pending_count(), 2)
        self.assertEqual(panel.invite_banner.pending_count(), 2)
        self.assertEqual(len(mgr.visible_toasts()), 0)

        panel.invite_banner.decline_btn.click()
        QApplication.processEvents()
        self.assertEqual(declined, [(ch_c, "小刚")])
        self.assertEqual(mgr.pending_count(), 1)
        self.assertEqual(panel.invite_banner.pending_count(), 1)
        self.assertEqual(len(mgr.visible_toasts()), 0)

        # 8) dismiss_channel / clear 同时移除持久化横幅条目与活跃 Toast
        mgr.dismiss_channel(ch_d)
        QApplication.processEvents()
        self.assertEqual(mgr.pending_count(), 0)
        self.assertEqual(panel.invite_banner.pending_count(), 0)
        self.assertFalse(panel.invite_banner.isVisible())

    def test_invite_toast_explicit_decision_and_banner_announcements_without_duplicate_speech(
        self,
    ) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        panel.show()
        self.addCleanup(panel.close)

        # 将焦点停留在其他控件上，验证邀请到达、轮换与清空均不抢占键盘焦点
        panel._toggle_panel_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._toggle_panel_btn)

        accepted: list[tuple[object, str]] = []
        declined: list[tuple[object, str]] = []
        mgr = ShareInviteManager(
            panel,
            on_accept=lambda ch, req: accepted.append((ch, req)),
            on_decline=lambda ch, req: declined.append((ch, req)),
            ttl_ms=5_000,
        )
        self.addCleanup(mgr.clear)

        def _make_ch(name: str) -> MagicMock:
            ch = MagicMock()
            ch.name = name
            ch.share_enabled = False
            ch.share_alive = False
            return ch

        ch_a = _make_ch("主房")
        ch_b = _make_ch("二房")

        captured: list[tuple[object, QAccessible.Event, str]] = []

        def _capture(ev: QAccessibleEvent) -> None:
            obj = ev.object()
            desc = obj.accessibleDescription() if hasattr(obj, "accessibleDescription") else ""
            captured.append((obj, ev.type(), desc))

        def _desc_events() -> list[tuple[object, QAccessible.Event]]:
            return [
                (obj, ev)
                for obj, ev, _ in captured
                if ev in (QAccessible.Event.DescriptionChanged, QAccessible.Event.Alert)
            ]

        with patch.object(QAccessible, "updateAccessibility", side_effect=_capture):
            # 1) 邀请到达：仅 ShareInviteBanner 发出一次 polite DescriptionChanged，Toast 不重复播报
            self.assertTrue(mgr.push_invite(ch_a, "小明"))
            QApplication.processEvents()
            self.assertIs(panel.focusWidget(), panel._toggle_panel_btn)
            self.assertEqual(len(mgr.visible_toasts()), 1)
            toast_a = mgr.visible_toasts()[0]
            self.assertIn("小明", panel.invite_banner.accessibleName())
            self.assertIn("主房", panel.invite_banner.accessibleName())
            self.assertIn("1", panel.invite_banner.accessibleName())
            self.assertEqual(
                _desc_events(),
                [(panel.invite_banner, QAccessible.Event.DescriptionChanged)],
            )
            self.assertFalse(any(obj is toast_a for obj, _, _ in captured))

            # 2) 第二条邀请入队：横幅更新待处理计数并再次播报，Toast 仍不重复播报
            captured.clear()
            self.assertTrue(mgr.push_invite(ch_b, "小红"))
            QApplication.processEvents()
            self.assertEqual(len(mgr.visible_toasts()), 2)
            toast_b = mgr.visible_toasts()[1]
            self.assertIn("2", panel.invite_banner.accessibleName())
            self.assertEqual(
                _desc_events(),
                [(panel.invite_banner, QAccessible.Event.DescriptionChanged)],
            )
            self.assertFalse(any(obj is toast_b for obj, _, _ in captured))

            # 3) 在 Toast 上点击「开启共享」：立即关闭 Toast、从横幅移除并轮换到下一条邀请且播报轮换
            captured.clear()
            toast_a.accept_btn.click()
            QApplication.processEvents()
            self.assertEqual(accepted, [(ch_a, "小明")])
            self.assertEqual(mgr.pending_count(), 1)
            self.assertEqual(panel.invite_banner.pending_count(), 1)
            self.assertEqual(len(mgr.visible_toasts()), 1)
            self.assertIn("小红", panel.invite_banner.accessibleName())
            self.assertIn("二房", panel.invite_banner.accessibleName())
            self.assertIn("1", panel.invite_banner.accessibleName())
            self.assertEqual(
                _desc_events(),
                [(panel.invite_banner, QAccessible.Event.DescriptionChanged)],
            )

            # 4) 在 Toast 上点击「暂不」：关闭最后一条邀请，横幅隐藏并播报关闭
            captured.clear()
            toast_b.decline_btn.click()
            QApplication.processEvents()
            self.assertEqual(declined, [(ch_b, "小红")])
            self.assertEqual(mgr.pending_count(), 0)
            self.assertEqual(panel.invite_banner.pending_count(), 0)
            self.assertEqual(len(mgr.visible_toasts()), 0)
            self.assertFalse(panel.invite_banner.isVisible())
            self.assertEqual(
                _desc_events(),
                [(panel.invite_banner, QAccessible.Event.DescriptionChanged)],
            )
            close_descs = [
                desc
                for obj, ev, desc in captured
                if obj is panel.invite_banner and ev == QAccessible.Event.DescriptionChanged
            ]
            self.assertTrue(any("已关闭" in desc for desc in close_descs))
            self.assertIs(panel.focusWidget(), panel._toggle_panel_btn)

            # 5) clear() 同时清理活跃 Toast 与持久化横幅并播报清空
            get_announcer().reset()
            self.assertTrue(mgr.push_invite(ch_a, "小明"))
            captured.clear()
            mgr.clear()
            QApplication.processEvents()
            self.assertEqual(mgr.pending_count(), 0)
            self.assertEqual(len(mgr.visible_toasts()), 0)
            self.assertFalse(panel.invite_banner.isVisible())
            self.assertEqual(
                _desc_events(),
                [(panel.invite_banner, QAccessible.Event.DescriptionChanged)],
            )

    def test_accepting_background_channel_invite_does_not_alter_active_share_button(self) -> None:
        vapp = self._make_viewer_app(
            [
                {"name": "主房", "addr": "127.0.0.1:5701"},
                {"name": "二房", "addr": "127.0.0.1:5702"},
            ]
        )
        ch0, ch1 = vapp.controller.channels
        # 当前激活频道 ch0 未共享
        vapp.panel.set_share_state(False)
        ch1.set_share = MagicMock(return_value=(True, "已开始共享屏幕"))  # type: ignore[method-assign]

        with patch("cooppeek.ui.dialogs.ShareInviteToast.show_corner", return_value=None):
            vapp._show_share_invite(ch1, "队友B")

        self.assertEqual(vapp.panel.invite_banner.pending_count(), 1)
        with patch.object(
            vapp,
            "_open_share_picker",
            return_value=ShareSelection(source_type="monitor", monitor=1),
        ):
            vapp.panel.invite_banner.accept_btn.click()
        self.assertTrue(
            _pump_until(
                lambda: ch1.set_share.call_count == 1 and not vapp._share_controller.has_in_flight()
            )
        )
        ch1.set_share.assert_called_once_with(True)
        # 活跃频道 ch0 的共享按钮必须保持 False（未被后台频道共享污染）
        self.assertFalse(vapp.panel._share_enabled)
        self.assertFalse(vapp.panel._share_pending)
        self.assertIn("二房", vapp.panel._status_bar_label.text())
        self.assertIs(vapp.controller.active_channel, ch0)

    def test_member_share_request_cooldown_blocks_spam_and_recovers(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        panel._member_request_cooldown_s = 0.08
        self.addCleanup(panel.close)

        panel.set_channels([_make_snap("主房", "127.0.0.1:5701")], 0)
        members = [
            RoomMember(
                id="peer:2",
                name="小明",
                addr="10.0.0.2",
                sharing=False,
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
        panel.set_room("小队", members, "local")

        requested: list[str] = []
        panel.sig_request_member_share.connect(requested.append)

        btn_p2 = panel._member_request_buttons["peer:2"]
        btn_p3 = panel._member_request_buttons["peer:3"]
        self.assertTrue(btn_p2.isEnabled())
        self.assertEqual(btn_p2.text(), "请他共享")

        # 第一次点击发送邀请并进入冷却待定态；重复点击/直接调用均被拦截
        btn_p2.click()
        self.assertEqual(requested, ["peer:2"])
        self.assertFalse(btn_p2.isEnabled())
        self.assertEqual(btn_p2.text(), "已邀请…")
        panel._on_member_share_requested("peer:2")
        self.assertEqual(requested, ["peer:2"])
        # 其他成员不受 peer:2 冷却影响
        self.assertTrue(btn_p3.isEnabled())

        # 房间刷新期间保留冷却待定态
        panel.set_room("小队", members, "local")
        btn_p2_refreshed = panel._member_request_buttons["peer:2"]
        self.assertFalse(btn_p2_refreshed.isEnabled())
        self.assertEqual(btn_p2_refreshed.text(), "已邀请…")

        # 冷却结束后自动恢复可点击状态
        self.assertTrue(
            _pump_until(lambda: panel._member_request_buttons["peer:2"].isEnabled(), timeout=1.0),
            "成员共享邀请冷却结束后未恢复按钮",
        )
        self.assertEqual(panel._member_request_buttons["peer:2"].text(), "请他共享")

    def test_channel_snapshot_share_metadata_and_demand_notifies_status(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        vapp.panel.show()
        ch = vapp.controller.channels[0]
        sess = MagicMock()
        sess.alive = True
        sess.source_label = "Hollow Knight"
        sess.quality_label = "720p · 60 FPS"
        sess.demand_active = True

        def _set_demand(active: bool) -> None:
            sess.demand_active = bool(active)

        sess.set_demand.side_effect = _set_demand
        ch._share = sess
        ch.share_enabled = True

        snap = ch.snapshot()
        self.assertTrue(snap.sharing)
        self.assertEqual(snap.share_source_label, "Hollow Knight")
        self.assertEqual(snap.share_quality_label, "720p · 60 FPS")
        self.assertTrue(snap.share_demand_active)

        vapp._sync_active_share_state()
        self.assertIn("Hollow Knight", vapp.panel._share_hint.text())
        self.assertIn("720p · 60 FPS", vapp.panel._share_hint.text())
        self.assertIn("队友观看中", vapp.panel._share_hint.text())
        self.assertFalse(vapp.panel._switch_share_btn.isHidden())

        # 收到 SHARE_DEMAND(active=False) 应立即触发状态刷新并更新为暂停上传文案
        ch._handle_ctrl(json.dumps({"action": "share_demand", "active": False}).encode("utf-8"))
        self.assertTrue(_pump_until(lambda: "无人观看" in vapp.panel._share_hint.text()))
        self.assertFalse(ch.snapshot().share_demand_active)

        # 恢复观看需求后立即切回观看中文案
        ch._handle_ctrl(json.dumps({"action": "share_demand", "active": True}).encode("utf-8"))
        self.assertTrue(_pump_until(lambda: "队友观看中" in vapp.panel._share_hint.text()))
        self.assertTrue(ch.snapshot().share_demand_active)

    def test_channel_switch_share_source_preserves_demand_and_omits_unshare(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        ch = vapp.controller.channels[0]
        c_sock, s_sock = socket.socketpair()
        self.addCleanup(c_sock.close)
        self.addCleanup(s_sock.close)
        s_sock.setblocking(False)
        ch._active_sock = c_sock
        ch.multiview = True
        ch.share_enabled = True

        old_sess = MagicMock()
        old_sess.alive = True
        old_sess.demand_active = False
        old_sess.source_label = "显示器 1"
        old_sess.quality_label = "720p · 30 FPS"
        ch._share = old_sess

        events: list[str] = []
        created_cfgs: list[dict[str, Any] | None] = []

        class _FakeSession:
            def __init__(
                self,
                _sock: Any,
                _tx: Any,
                _cfg: Any,
                _name: str,
                *,
                send_fn: Any = None,
                share_config: dict[str, Any] | None = None,
            ) -> None:
                del send_fn
                created_cfgs.append(share_config)
                self._demand_flag = True
                self.alive = False
                self.source_label = "Valorant"
                self.quality_label = "1080p · 60 FPS"

            @property
            def demand_active(self) -> bool:
                return self._demand_flag

            def set_demand(self, active: bool) -> None:
                events.append("set_demand:%s" % active)
                self._demand_flag = bool(active)

            def start(self) -> _FakeSession:
                events.append("start")
                self.alive = True
                return self

            def signal_stop(self) -> None:
                self.alive = False

            def stop(self) -> None:
                self.alive = False

        new_cfg = {
            "source_type": "window",
            "monitor": 1,
            "window_hwnd": 8888,
            "window_title": "Valorant",
            "backend": "mss",
            "fps": 60,
            "target_width": 1920,
        }
        with patch("cooppeek.viewer.channel.ScreenShareSession", _FakeSession):
            ok, msg = ch.switch_share_source(new_cfg)

        self.assertTrue(ok)
        self.assertIn("已切换共享源", msg)
        old_sess.stop.assert_called_once()
        # 新会话必须在 start() 之前先恢复 demand=False，避免无人观看时上传帧
        self.assertEqual(events, ["set_demand:False", "start"])
        self.assertEqual(created_cfgs, [new_cfg])
        # 热切换期间绝不向服务端发送 Act.UNSHARE
        with self.assertRaises(BlockingIOError):
            s_sock.recv(1024)

        snap = ch.snapshot()
        self.assertTrue(snap.sharing)
        self.assertEqual(snap.share_source_label, "Valorant")
        self.assertEqual(snap.share_quality_label, "1080p · 60 FPS")
        self.assertFalse(snap.share_demand_active)

        # 断连或未共享状态下调用 switch_share_source 返回明确失败原因
        ch._active_sock = None
        ok_disc, msg_disc = ch.switch_share_source(new_cfg)
        self.assertFalse(ok_disc)
        self.assertIn("尚未连接", msg_disc)

        ch._active_sock = c_sock
        ch.share_enabled = False
        ok_off, msg_off = ch.switch_share_source(new_cfg)
        self.assertFalse(ok_off)
        self.assertIn("未开启", msg_off)

    def test_switch_share_source_canceled_picker_noop_and_live_swap_flow(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        ch = vapp.controller.channels[0]
        sess = MagicMock()
        sess.alive = True
        sess.source_label = "显示器 1"
        sess.quality_label = "720p · 30 FPS"
        sess.demand_active = True
        ch._share = sess
        ch.share_enabled = True
        vapp._sync_active_share_state()

        # 1. 取消选择器：保持当前共享运行，不发起任何切换请求
        with (
            patch.object(vapp, "_open_share_picker", return_value=None),
            patch.object(ch, "switch_share_source") as spy_switch,
        ):
            vapp.panel._switch_share_btn.click()
        spy_switch.assert_not_called()
        self.assertFalse(vapp._share_controller.has_in_flight())
        self.assertTrue(vapp.panel._share_enabled)
        self.assertIn("显示器 1", vapp.panel._share_hint.text())

        # 2. 确认新源：进入待定切换态、禁用双按钮，完成后刷新源信息与状态栏
        started = threading.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)

        def _fake_swap(cfg: dict[str, Any] | None) -> tuple[bool, str]:
            started.set()
            gate.wait(timeout=1.5)
            assert cfg is not None
            new_sess = MagicMock()
            new_sess.alive = True
            new_sess.source_label = str(cfg.get("window_title", ""))
            new_sess.quality_label = "1080p · 60 FPS"
            new_sess.demand_active = True
            ch._share = new_sess
            ch.share_enabled = True
            return True, "已切换共享源"

        ch.switch_share_source = _fake_swap  # type: ignore[method-assign]
        sel = ShareSelection(
            source_type="window",
            monitor=1,
            window_hwnd=5555,
            window_title="Elden Ring",
            backend="mss",
            target_width=1920,
            fps=60,
        )
        with patch.object(vapp, "_open_share_picker", return_value=sel):
            vapp.panel._switch_share_btn.click()

        self.assertTrue(started.wait(timeout=1.0))
        self.assertTrue(vapp.panel._share_pending)
        self.assertFalse(vapp.panel._share_btn.isEnabled())
        self.assertFalse(vapp.panel._switch_share_btn.isEnabled())
        self.assertIn("正在切换共享源", vapp.panel._share_btn.text())

        gate.set()
        self.assertTrue(_pump_until(lambda: not vapp._share_controller.has_in_flight()))
        self.assertFalse(vapp.panel._share_pending)
        self.assertTrue(vapp.panel._share_enabled)
        self.assertTrue(vapp.panel._share_btn.isEnabled())
        self.assertTrue(vapp.panel._switch_share_btn.isEnabled())
        self.assertIn("Elden Ring", vapp.panel._share_hint.text())
        self.assertIn("1080p · 60 FPS", vapp.panel._share_hint.text())
        self.assertIn("Elden Ring", vapp.panel._status_bar_label.text())
        self.assertEqual(vapp.controller.share_settings["window_title"], "Elden Ring")

        # 3. 切换失败且底层会话已停止：回退到实际未共享状态并展示错误提示
        def _fail_swap(_cfg: dict[str, Any] | None) -> tuple[bool, str]:
            ch._share = None
            ch.share_enabled = False
            return False, "连接已断开，无法切换共享源"

        ch.switch_share_source = _fail_swap  # type: ignore[method-assign]
        with patch.object(vapp, "_open_share_picker", return_value=sel):
            vapp.panel._switch_share_btn.click()
        self.assertTrue(_pump_until(lambda: not vapp._share_controller.has_in_flight()))
        self.assertFalse(vapp.panel._share_enabled)
        self.assertTrue(vapp.panel._switch_share_btn.isHidden())
        self.assertTrue(vapp.panel._status_bar_label.is_error())
        self.assertIn("连接已断开", vapp.panel._status_bar_label.text())

    def test_viewer_panel_share_dock_states_and_focus_relocation(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        panel.show()
        self.addCleanup(panel.close)

        panel.set_channels([_make_snap("主房", "127.0.0.1:5701")], 0)
        QApplication.processEvents()

        # 空闲未共享态：隐藏「切换共享源」按钮
        self.assertTrue(panel._switch_share_btn.isHidden())
        self.assertEqual(panel._share_btn.text(), "共享我的屏幕")

        # 待开启态：禁用按钮且隐藏切换源按钮
        panel.set_share_state(True, pending=True)
        self.assertFalse(panel._share_btn.isEnabled())
        self.assertFalse(panel._switch_share_btn.isEnabled())
        self.assertTrue(panel._switch_share_btn.isHidden())

        # 活跃共享（队友观看中）
        panel.set_share_state(
            True,
            pending=False,
            source_label="显示器 1",
            quality_label="720p · 30 FPS",
            demand_active=True,
        )
        self.assertFalse(panel._switch_share_btn.isHidden())
        self.assertTrue(panel._switch_share_btn.isEnabled())
        self.assertIn("显示器 1", panel._share_hint.text())
        self.assertIn("720p · 30 FPS", panel._share_hint.text())
        self.assertIn("队友观看中", panel._share_hint.text())

        # 活跃共享（无人观看暂停上传）
        panel.set_share_state(
            True,
            pending=False,
            source_label="显示器 1",
            quality_label="720p · 30 FPS",
            demand_active=False,
        )
        self.assertIn("无人观看（已暂停上传）", panel._share_hint.text())

        # 焦点在「切换共享源」按钮上进入切换待定态时，焦点必须迁出并禁用双按钮
        panel._switch_share_btn.setFocus(Qt.FocusReason.OtherFocusReason)
        QApplication.processEvents()
        panel.set_share_state(True, pending=True, switching=True)
        self.assertFalse(panel._share_btn.isEnabled())
        self.assertFalse(panel._switch_share_btn.isEnabled())
        self.assertFalse(panel._is_focus_within(panel._switch_share_btn))

        # 切换完成后更新新源摘要并恢复可用
        panel.set_share_state(
            True,
            pending=False,
            source_label="Hollow Knight",
            quality_label="1080p · 60 FPS",
            demand_active=True,
        )
        self.assertTrue(panel._share_btn.isEnabled())
        self.assertTrue(panel._switch_share_btn.isEnabled())
        self.assertIn("Hollow Knight", panel._share_hint.text())
        self.assertIn("1080p · 60 FPS", panel._share_hint.text())
        self.assertIn("队友观看中", panel._share_hint.text())


if __name__ == "__main__":
    unittest.main()
