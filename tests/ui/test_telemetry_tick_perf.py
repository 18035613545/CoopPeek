# -*- coding: utf-8 -*-
"""500ms 遥测轮询稳态零抖动回归测试：频道轨复用、样式守卫、共享健康与隐藏面板跳过。"""

from __future__ import annotations

import copy
import time
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import ChannelRailButton, get_announcer
from cooppeek.viewer.channel import ChannelSnapshot


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


def _make_snap(
    name: str,
    addr: str,
    *,
    status: str = "receiving",
    sharing: bool = False,
    fps: float = 60.0,
) -> ChannelSnapshot:
    return ChannelSnapshot(
        name=name,
        addr=addr,
        status=status,
        auth_msg="",
        fps=fps,
        latency_ms=14.0,
        latency_p50=13.0,
        latency_p95=20.0,
        video_mode=True,
        codec_name="H.264",
        watch_source="local",
        sharing=sharing,
        backlog_ms=0.0,
        drop_pct=0.0,
        room_name="小队",
        member_count=2,
    )


class TestTelemetryTickPerf(unittest.TestCase):
    def setUp(self) -> None:
        get_announcer().reset()

    def test_steady_state_rail_reuse_and_in_place_updates(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        snaps = [
            _make_snap("主房", "127.0.0.1:5701", status="receiving", sharing=False),
            _make_snap("二房", "127.0.0.1:5702", status="connecting", sharing=False),
        ]
        panel.set_channels(snaps, 0)
        initial_btns = list(panel._rail_buttons)
        self.assertEqual(len(initial_btns), 2)

        style_cls = type(panel._share_btn.style())
        orig_del = QWidget.deleteLater
        orig_ss = QWidget.setStyleSheet
        orig_tip = QWidget.setToolTip
        counts = {"del": 0, "ss": 0, "tip": 0}

        def _spy_del(widget: QWidget) -> None:
            counts["del"] += 1
            orig_del(widget)

        def _spy_ss(widget: QWidget, qss: str) -> None:
            counts["ss"] += 1
            orig_ss(widget, qss)

        def _spy_tip(widget: QWidget, tip: str) -> None:
            counts["tip"] += 1
            orig_tip(widget, tip)

        with (
            patch.object(
                ChannelRailButton, "__init__", autospec=True, side_effect=ChannelRailButton.__init__
            ) as mock_init,
            patch.object(QWidget, "deleteLater", new=_spy_del),
            patch.object(style_cls, "unpolish", autospec=True) as mock_unpolish,
            patch.object(style_cls, "polish", autospec=True) as mock_polish,
            patch.object(QWidget, "setStyleSheet", new=_spy_ss),
            patch.object(QWidget, "setToolTip", new=_spy_tip),
        ):
            # 稳态重复刷新：零重建、零 deleteLater、零 repolish、零 setStyleSheet、零 setToolTip
            panel.set_channels(snaps, 0)
            self.assertEqual(panel._rail_buttons, initial_btns)
            self.assertEqual(mock_init.call_count, 0)
            self.assertEqual(counts["del"], 0)
            self.assertEqual(mock_unpolish.call_count, 0)
            self.assertEqual(mock_polish.call_count, 0)
            self.assertEqual(counts["ss"], 0)
            self.assertEqual(counts["tip"], 0)

            # 原地切换激活频道：不重建控件，仅更新旧/新激活槽位
            panel.set_channels(snaps, 1)
            self.assertEqual(panel._rail_buttons, initial_btns)
            self.assertEqual(mock_init.call_count, 0)
            self.assertEqual(counts["del"], 0)
            self.assertEqual(initial_btns[0]._btn.property("active"), "false")
            self.assertEqual(initial_btns[1]._btn.property("active"), "true")
            self.assertEqual(initial_btns[0]._indicator.height(), 0)
            self.assertEqual(initial_btns[1]._indicator.height(), 24)
            self.assertEqual(mock_unpolish.call_count, 2)
            self.assertEqual(mock_polish.call_count, 2)

            # 仅状态变化：原地刷新状态点与提示，不重建也不 repolish 按钮
            mock_unpolish.reset_mock()
            mock_polish.reset_mock()
            updated = [
                _make_snap("主房", "127.0.0.1:5701", status="receiving", sharing=False),
                _make_snap("二房", "127.0.0.1:5702", status="receiving", sharing=False),
            ]
            panel.set_channels(updated, 1)
            self.assertEqual(panel._rail_buttons, initial_btns)
            self.assertEqual(mock_init.call_count, 0)
            self.assertEqual(mock_unpolish.call_count, 0)
            self.assertEqual(mock_polish.call_count, 0)
            self.assertIn("在线接收中", initial_btns[1].toolTip())
            self.assertNotIn("receiving", initial_btns[1].toolTip())
            self.assertIn("在线接收中", initial_btns[1]._btn.accessibleName())

    def test_channel_add_remove_and_empty_rebuild(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        s1 = _make_snap("房1", "127.0.0.1:5701")
        s2 = _make_snap("房2", "127.0.0.1:5702")

        panel.set_channels([s1], 0)
        first_btn = panel._rail_buttons[0]
        self.assertEqual(len(panel._rail_buttons), 1)

        # 添加频道应原地复用既有轨道按钮并正确绑定新索引
        panel.set_channels([s1, s2], 1)
        self.assertEqual(len(panel._rail_buttons), 2)
        self.assertIs(panel._rail_buttons[0], first_btn)
        clicked: list[int] = []
        panel.sig_select_channel.connect(clicked.append)
        panel._rail_buttons[1]._btn.click()
        self.assertEqual(clicked, [1])

        # 清空频道应重置缓存，再次添加时能干净重建
        panel.set_channels([], 0)
        self.assertEqual(panel._rail_buttons, [])
        self.assertEqual(panel._rail_keys, [])
        self.assertEqual(panel._stage_stack.currentIndex(), 0)

        panel.set_channels([s2], 0)
        self.assertEqual(len(panel._rail_buttons), 1)
        self.assertEqual(panel._rail_keys, [("房2", "127.0.0.1:5702")])
        self.assertEqual(panel._stage_stack.currentIndex(), 1)

    def test_viewer_panel_share_state_and_status_guards(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        style_cls = type(panel._share_btn.style())
        with (
            patch.object(style_cls, "unpolish", autospec=True) as mock_unpolish,
            patch.object(style_cls, "polish", autospec=True) as mock_polish,
        ):
            # 构造后首次调用必须应用初始样式
            panel.set_share_state(False)
            self.assertEqual(mock_unpolish.call_count, 1)
            self.assertEqual(mock_polish.call_count, 1)

            # 状态未变化时直接返回
            panel.set_share_state(False)
            self.assertEqual(mock_unpolish.call_count, 1)
            self.assertEqual(mock_polish.call_count, 1)

            # 状态翻转时应用新样式
            panel.set_share_state(True)
            self.assertEqual(mock_unpolish.call_count, 2)
            self.assertEqual(mock_polish.call_count, 2)
            self.assertEqual(panel._share_btn.property("variant"), "danger")

            panel.set_share_state(True)
            self.assertEqual(mock_unpolish.call_count, 2)
            self.assertEqual(mock_polish.call_count, 2)

        status_widget = panel._status_bar_label
        with (
            patch.object(
                status_widget._text_lbl, "setText", wraps=status_widget._text_lbl.setText
            ) as mock_text,
            patch.object(
                status_widget._text_lbl,
                "setStyleSheet",
                wraps=status_widget._text_lbl.setStyleSheet,
            ) as mock_text_ss,
            patch.object(
                status_widget._icon_lbl,
                "setStyleSheet",
                wraps=status_widget._icon_lbl.setStyleSheet,
            ) as mock_icon_ss,
        ):
            # 同文本同 error 状态：零 setText、零 setStyleSheet
            panel.set_status("就绪", error=False)
            self.assertEqual(mock_text.call_count, 0)
            self.assertEqual(mock_text_ss.call_count, 0)
            self.assertEqual(mock_icon_ss.call_count, 0)

            # 仅文本变化、error 仍为 False：更新文本但不重设样式表
            panel.set_status("已切换到频道「主房」", error=False)
            self.assertEqual(mock_text.call_count, 1)
            self.assertEqual(mock_text_ss.call_count, 0)
            self.assertEqual(mock_icon_ss.call_count, 0)

            # error 标志变化：更新文本并重设样式表
            panel.set_status("连接失败", error=True)
            self.assertEqual(mock_text.call_count, 2)
            self.assertEqual(mock_text_ss.call_count, 1)
            self.assertEqual(mock_icon_ss.call_count, 1)
            self.assertIn("连接失败", status_widget.text())

    def test_viewer_app_share_health_none_vs_error(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5701"}]
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        vapp.panel.show()
        snap = _make_snap("主房", "127.0.0.1:5701", sharing=True)
        vapp.controller.get_snapshots = MagicMock(return_value=[snap])  # type: ignore[method-assign]
        active = vapp.controller.active_channel
        assert active is not None
        active.get_frame = MagicMock(return_value=(0, None))  # type: ignore[method-assign]
        active.check_share_health = MagicMock(return_value=None)  # type: ignore[method-assign]

        vapp.panel.set_status("正在观看主房", error=False)
        vapp.panel.set_share_state(True)

        # 健康时 check_share_health() 返回 None，不得覆写状态栏或关闭共享态
        vapp._on_telemetry_tick()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if (
                active.check_share_health.call_count >= 1
                and "share_health" not in vapp._in_flight_actions
            ):
                break
            time.sleep(0.005)
        self.assertEqual(vapp.panel._status_bar_label.text(), "正在观看主房")
        self.assertFalse(vapp.panel._status_bar_label.is_error())
        self.assertTrue(vapp.panel._share_enabled)

        # 异常终止返回非空错误串时，关闭共享态并在状态栏展示原因
        active.check_share_health = MagicMock(return_value="采集设备已断开")  # type: ignore[method-assign]
        snap_stopped = _make_snap("主房", "127.0.0.1:5701", sharing=False)
        vapp.controller.get_snapshots = MagicMock(return_value=[snap_stopped])  # type: ignore[method-assign]
        vapp._on_telemetry_tick()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if vapp.panel._status_bar_label.is_error():
                break
            time.sleep(0.005)
        self.assertFalse(vapp.panel._share_enabled)
        self.assertTrue(vapp.panel._status_bar_label.is_error())
        self.assertIn("采集设备已断开", vapp.panel._status_bar_label.text())

    def test_viewer_app_hidden_panel_skip_reopen_sync_and_snapshot_reuse(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5701"}]
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        snap = _make_snap("主房", "127.0.0.1:5701", fps=60.0)
        active = vapp.controller.active_channel
        assert active is not None
        active.get_frame = MagicMock(return_value=(0, None))  # type: ignore[method-assign]
        active.snapshot = MagicMock(return_value=snap)  # type: ignore[method-assign]
        vapp.controller.get_snapshots = MagicMock(return_value=[snap])  # type: ignore[method-assign]

        # 面板隐藏时跳过 panel.set_channels()，但悬浮窗遥测照常刷新
        vapp.panel.hide()
        with patch.object(vapp.panel, "set_channels", wraps=vapp.panel.set_channels) as mock_set_ch:
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(mock_set_ch.call_count, 0)
            self.assertEqual(active.snapshot.call_count, 1)

        # 面板最小化时同样跳过 panel.set_channels()
        vapp.panel.show()
        with (
            patch.object(vapp.panel, "isMinimized", return_value=True),
            patch.object(vapp.panel, "set_channels", wraps=vapp.panel.set_channels) as mock_set_ch,
        ):
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(mock_set_ch.call_count, 0)

        # 面板可见且未最小化时：复用 snaps 中的活跃快照，不再重复调用 active.snapshot()
        active.snapshot.reset_mock()
        with patch.object(vapp.panel, "set_channels", wraps=vapp.panel.set_channels) as mock_set_ch:
            vapp._refresh_channels_and_overlay_text()
            self.assertEqual(mock_set_ch.call_count, 1)
            self.assertEqual(active.snapshot.call_count, 0)

        # active_idx 越界时安全回退到 active.snapshot()
        vapp.controller.get_snapshots = MagicMock(return_value=[])  # type: ignore[method-assign]
        vapp._refresh_channels_and_overlay_text()
        self.assertEqual(active.snapshot.call_count, 1)

        # toggle_panel() 重新打开隐藏面板时立即同步全部视图
        vapp.controller.get_snapshots = MagicMock(return_value=[snap])  # type: ignore[method-assign]
        vapp.panel.hide()
        with patch.object(
            vapp, "_refresh_all_views", wraps=vapp._refresh_all_views
        ) as mock_refresh:
            vapp.toggle_panel()
            self.assertTrue(vapp.panel.isVisible())
            self.assertEqual(mock_refresh.call_count, 1)

    def test_host_console_set_frp_status_idempotent(self) -> None:
        win = HostConsoleWindow(runtime=None, monitors=["0: 全部屏幕 (1920x1080)"])
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(win.close)

        style_cls = type(win._frp_toggle_btn.style())
        with (
            patch.object(style_cls, "unpolish", autospec=True) as mock_unpolish,
            patch.object(style_cls, "polish", autospec=True) as mock_polish,
        ):
            win.set_frp_status(False)
            self.assertEqual(mock_unpolish.call_count, 1)
            self.assertEqual(mock_polish.call_count, 1)

            # 相同状态重复调用：零 repolish
            win.set_frp_status(False)
            self.assertEqual(mock_unpolish.call_count, 1)
            self.assertEqual(mock_polish.call_count, 1)

            # 翻转状态时 repolish 一次
            win.set_frp_status(True)
            self.assertEqual(mock_unpolish.call_count, 2)
            self.assertEqual(mock_polish.call_count, 2)
            self.assertEqual(win._frp_toggle_btn.property("variant"), "danger")

            win.set_frp_status(True)
            self.assertEqual(mock_unpolish.call_count, 2)
            self.assertEqual(mock_polish.call_count, 2)


if __name__ == "__main__":
    unittest.main()
