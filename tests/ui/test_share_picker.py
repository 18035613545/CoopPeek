# -*- coding: utf-8 -*-
"""测试共享选择器对话框、观看端共享前拦截/配置隔离与房主端窗口采集控制。"""

from __future__ import annotations

import copy
import time
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QComboBox, QListWidget

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.media.windows import WindowInfo
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.share_picker import (
    SharePickerDialog,
    ShareSelection,
    bgr_to_qpixmap,
)
from cooppeek.ui.viewer_app import ViewerApp


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


def _pump_until(pred: Any, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.005)
    QApplication.processEvents()
    return bool(pred())


class SharePickerDialogTests(unittest.TestCase):
    def test_bgr_to_qpixmap_handles_odd_width_alignment_and_placeholder(self) -> None:
        # 854 与 193 宽度均不是 4 字节对齐的 3 通道行宽，验证按 bytesPerLine 逐行拷贝不崩溃
        for w, h in ((854, 480), (193, 109), (320, 180)):
            bgr = np.full((h, w, 3), 140, dtype=np.uint8)
            pix = bgr_to_qpixmap(bgr, width=192, height=108)
            self.assertFalse(pix.isNull())
            self.assertEqual((pix.width(), pix.height()), (192, 108))

        placeholder = bgr_to_qpixmap(None, width=192, height=108, placeholder="暂无预览")
        self.assertFalse(placeholder.isNull())
        self.assertEqual((placeholder.width(), placeholder.height()), (192, 108))

    def test_picker_tabs_refresh_presets_and_accessibility_labels(self) -> None:
        win_batches = [
            [
                WindowInfo(
                    hwnd=1001,
                    title="Elden Ring",
                    process_name="eldenring.exe",
                    pid=4200,
                    rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
                    minimized=False,
                ),
            ],
            [
                WindowInfo(
                    hwnd=1001,
                    title="Elden Ring",
                    process_name="eldenring.exe",
                    pid=4200,
                    rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
                    minimized=False,
                ),
                WindowInfo(
                    hwnd=1002,
                    title="Cyberpunk 2077",
                    process_name="Cyberpunk2077.exe",
                    pid=4201,
                    rect={"left": 100, "top": 100, "width": 1280, "height": 720},
                    minimized=True,
                ),
            ],
        ]
        call_idx = {"n": 0}

        def _list_wins() -> list[WindowInfo]:
            i = min(call_idx["n"], len(win_batches) - 1)
            call_idx["n"] += 1
            return win_batches[i]

        monitors = [
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
        ]
        fake_thumb = np.full((108, 192, 3), 80, dtype=np.uint8)

        dlg = SharePickerDialog(
            initial_settings={"source_type": "window", "fps": 60, "target_width": 1920},
            windows_provider=_list_wins,
            monitors_provider=lambda: monitors,
            window_thumb_provider=lambda _w: fake_thumb,
            monitor_thumb_provider=lambda _r: fake_thumb,
        )
        self.addCleanup(dlg.close)

        # 验证所有交互表单控件都有无障碍名称（对齐 WCAG 审计）
        for w in [*dlg.findChildren(QListWidget), *dlg.findChildren(QComboBox)]:
            self.assertTrue(bool(w.accessibleName().strip()), "控件缺少 accessibleName: %r" % w)

        self.assertEqual(dlg._win_list.count(), 1)
        self.assertEqual(dlg._scr_list.count(), 2)
        sel = dlg.current_selection()
        self.assertIsNotNone(sel)
        assert sel is not None
        self.assertEqual(sel.source_type, "window")
        self.assertEqual(sel.window_hwnd, 1001)
        self.assertEqual(sel.fps, 60)
        self.assertEqual(sel.target_width, 1920)

        # 点击刷新按钮重新枚举窗口
        dlg._refresh_btn.click()
        self.assertEqual(dlg._win_list.count(), 2)
        dlg._win_list.setCurrentRow(1)
        sel2 = dlg.current_selection()
        self.assertIsNotNone(sel2)
        assert sel2 is not None
        self.assertEqual(sel2.window_hwnd, 1002)
        self.assertEqual(sel2.window_title, "Cyberpunk 2077")

        # 切换到「整个屏幕」页并确认（默认首项为主显示器 1）
        dlg._tabs.setCurrentIndex(1)
        dlg._scr_list.setCurrentRow(0)
        dlg._on_confirm()
        self.assertIsNotNone(dlg.result_selection)
        assert dlg.result_selection is not None
        self.assertEqual(dlg.result_selection.source_type, "monitor")
        self.assertEqual(dlg.result_selection.monitor, 1)


class ViewerSharePickerIntegrationTests(unittest.TestCase):
    def _make_viewer_app(self) -> ViewerApp:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5701"}]
        cfg["host"]["fps"] = 60
        cfg["host"]["capture"]["monitor"] = 2
        cfg["host"]["codec"]["target_width"] = 1920
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)
        return vapp

    def test_cancel_picker_never_starts_share_for_toggle_or_invite(self) -> None:
        vapp = self._make_viewer_app()
        ch = vapp.controller.active_channel
        assert ch is not None
        ch.status = "receiving"
        ch.set_share = MagicMock(return_value=(True, "ok"))  # type: ignore[method-assign]

        # 1. 点击共享按钮 -> 取消选择器：不得启动共享
        with patch.object(vapp, "_open_share_picker", return_value=None) as picker:
            vapp._on_toggle_share(True)
        picker.assert_called_once()
        ch.set_share.assert_not_called()
        self.assertFalse(vapp.panel._share_enabled)
        self.assertIn("已取消屏幕共享", vapp.panel._status_bar_label.text())

        # 2. 接受队友共享邀请 -> 取消选择器：不得启动共享
        with patch.object(vapp, "_open_share_picker", return_value=None) as picker2:
            vapp._on_invite_accepted(ch, "队友A")
        picker2.assert_called_once()
        ch.set_share.assert_not_called()

    def test_confirm_picker_persists_viewer_share_without_mutating_host_defaults(self) -> None:
        vapp = self._make_viewer_app()
        ch = vapp.controller.active_channel
        assert ch is not None
        ch.status = "receiving"
        ch.set_share = MagicMock(return_value=(True, "已开始共享"))  # type: ignore[method-assign]

        chosen = ShareSelection(
            source_type="window",
            monitor=1,
            window_hwnd=8888,
            window_title="Baldur's Gate 3",
            process_name="bg3.exe",
            backend="mss",
            target_width=1280,
            fps=30,
        )
        with (
            patch.object(vapp, "_open_share_picker", return_value=chosen),
            patch.object(vapp.controller._saver, "schedule") as save_sched,
        ):
            vapp._on_toggle_share(True)
            self.assertTrue(
                _pump_until(
                    lambda: (
                        ch.set_share.call_count == 1 and not vapp._share_controller.has_in_flight()
                    )
                )
            )

        # 验证仅持久化 viewer 节，且宿主机默认参数原封不动
        save_sched.assert_called_once()
        self.assertEqual(save_sched.call_args[0][1], "viewer")
        self.assertEqual(vapp.controller.share_settings["source_type"], "window")
        self.assertEqual(vapp.controller.share_settings["window_hwnd"], 8888)
        self.assertEqual(vapp.controller.share_settings["fps"], 30)
        self.assertEqual(vapp.controller.cfg["host"]["fps"], 60)
        self.assertEqual(vapp.controller.cfg["host"]["capture"]["monitor"], 2)
        self.assertEqual(vapp.controller.cfg["host"]["codec"]["target_width"], 1920)
        self.assertEqual(ch._share_config["window_hwnd"], 8888)

    def test_share_health_surfaces_minimized_pause_and_closed_window_error(self) -> None:
        vapp = self._make_viewer_app()
        ch = vapp.controller.active_channel
        assert ch is not None
        ch.share_enabled = True

        # 1. 窗口最小化时状态栏显示冻结提示（非错误）
        vapp._on_share_health_result(([], "目标窗口已最小化，画面暂时冻结"))
        self.assertIn("最小化", vapp.panel._status_bar_label.text())
        self.assertFalse(vapp.panel._status_bar_label.is_error())

        # 2. 窗口关闭导致共享终止时状态栏显示错误原因
        vapp._on_share_health_result(
            ([(ch, "共享窗口已关闭，请重新点击「共享」选择新窗口或屏幕")], "")
        )
        self.assertTrue(vapp.panel._status_bar_label.is_error())
        self.assertIn("共享窗口已关闭", vapp.panel._status_bar_label.text())


class HostConsoleWindowCaptureTests(unittest.TestCase):
    def test_host_console_window_selection_refresh_and_status_banner(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        runtime = MagicMock()
        runtime.cfg = cfg
        runtime.frp = MagicMock()
        runtime.frp.is_running.return_value = False
        runtime.update_capture.return_value = True
        runtime.get_snapshot.return_value = {
            "fps": 0.0,
            "capture_fps": 0.0,
            "capture_backend": "mss",
            "capture_window_state": "minimized",
            "capture_status": "目标窗口已最小化，画面暂时冻结",
            "encoder": "x264",
            "bitrate_kbps": 3000,
            "client_count": 0,
            "bound_addr": "0.0.0.0",
            "port": 5700,
            "perf": {
                "capture_window_state": "minimized",
                "capture_status": "目标窗口已最小化，画面暂时冻结",
            },
            "net_status": {"state": "ok", "detail": "就绪"},
            "frp_running": False,
            "clients": [],
        }

        win1 = WindowInfo(
            hwnd=5001,
            title="Monster Hunter",
            process_name="mh.exe",
            pid=3001,
            rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            minimized=False,
        )
        win2 = WindowInfo(
            hwnd=5002,
            title="Factorio",
            process_name="factorio.exe",
            pid=3002,
            rect={"left": 10, "top": 10, "width": 1600, "height": 900},
            minimized=False,
        )

        console = HostConsoleWindow(
            runtime=runtime,
            monitors=["0: 全部屏幕 (1920x1080)", "1: 1920x1080 @(0,0)"],
            windows=[win1],
        )
        self.addCleanup(console.close)

        # 刷新源列表后出现新窗口
        with (
            patch.object(
                console,
                "_probe_monitors",
                return_value=["0: 全部屏幕 (1920x1080)", "1: 1920x1080 @(0,0)"],
            ),
            patch.object(console, "_probe_windows", return_value=[win1, win2]),
        ):
            console._on_refresh_capture_sources()

        self.assertEqual(console._win_combo.count(), 2)
        # 选择「追踪指定窗口」并选中 Factorio，点击应用
        mode_idx = console._capture_mode_combo.findData("window")
        console._capture_mode_combo.setCurrentIndex(mode_idx)
        console._win_combo.setCurrentIndex(1)
        console._on_apply_capture()
        self.assertTrue(_pump_until(lambda: runtime.update_capture.call_count == 1))

        _, kwargs = runtime.update_capture.call_args
        self.assertEqual(kwargs["window_hwnd"], 5002)
        self.assertEqual(kwargs["window_title"], "Factorio")
        self.assertIsNone(kwargs["region"])

        # 轮询快照时，采集页横幅显示最小化告警
        console._on_poll()
        self.assertFalse(console._capture_warn_frame.isHidden())
        self.assertIn("最小化", console._capture_warn_lbl.text())


if __name__ == "__main__":
    unittest.main()
