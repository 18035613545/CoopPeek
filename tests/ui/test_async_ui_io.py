# -*- coding: utf-8 -*-
"""UI 后台工作池异步卸载与并发回归测试：背压延迟、防重入、切源合并与错误主线程回传。"""

from __future__ import annotations

import copy
import socket
import threading
import time
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.messages import RoomMember, RoomState
from cooppeek.ui.host_console import HostConsoleWindow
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


class _FakeHostRuntime:
    """最小化 HostRuntime 替身，用于测试 HostConsoleWindow._on_toggle_frp 异步行为。"""

    def __init__(self, frp: Any) -> None:
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.frp = frp

    def get_snapshot(self) -> dict[str, Any]:
        return {
            "startup_error": None,
            "server_up": True,
            "bound_addr": "127.0.0.1",
            "port": 5700,
            "perf": {},
            "net_status": {"state": "ok", "detail": "就绪"},
            "frp_running": bool(self.frp.is_running()),
            "clients": [],
        }


class TestAsyncUiIo(unittest.TestCase):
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

    def test_viewer_slots_return_under_5ms_on_backpressured_socket(self) -> None:
        vapp = self._make_viewer_app(
            [
                {"name": "主房", "addr": "127.0.0.1:5701"},
                {"name": "二房", "addr": "127.0.0.1:5702"},
            ]
        )
        active = vapp.controller.active_channel
        assert active is not None
        active.room_state = RoomState(
            room_name="开黑房",
            self_id="peer:self",
            members=[
                RoomMember(id="peer:2", name="队友A", addr="10.0.0.2", sharing=True, watching="local", stale=False),
                RoomMember(id="peer:3", name="队友B", addr="10.0.0.3", sharing=False, watching="local", stale=False),
            ],
        )

        # 构造背压 socket，并故意占用 _tx_lock 模拟网络发送阻塞
        c_sock, s_sock = socket.socketpair()
        self.addCleanup(c_sock.close)
        self.addCleanup(s_sock.close)
        active._active_sock = c_sock

        release_evt = threading.Event()
        self.addCleanup(release_evt.set)

        def _slow_send(*_args: Any, **_kwargs: Any) -> None:
            release_evt.wait(timeout=1.0)
            raise OSError("simulated backpressure")

        def _slow_stop() -> None:
            release_evt.wait(timeout=1.0)

        active._send_locked = _slow_send  # type: ignore[method-assign]
        active.stop = _slow_stop  # type: ignore[method-assign]
        # 让 check_share_health 也进入慢路径
        fake_share = MagicMock()
        fake_share.alive = False
        fake_share.exit_reason = "模拟中断"
        active._share = fake_share
        active.share_enabled = True

        with patch.object(vapp.controller, "save_channels", side_effect=lambda: release_evt.wait(timeout=1.0)):
            for label, fn in (
                ("_on_select_source", lambda: vapp._on_select_source("peer:2")),
                ("_step_source", lambda: vapp._step_source(1)),
                ("_on_toggle_share", lambda: vapp._on_toggle_share(True)),
                ("_on_request_member_share", lambda: vapp._on_request_member_share("peer:3")),
                ("_on_telemetry_tick", vapp._on_telemetry_tick),
                ("_on_remove_channel", lambda: vapp._on_remove_channel(0)),
            ):
                t0 = time.perf_counter()
                fn()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(
                    elapsed_ms,
                    5.0,
                    "%s 阻塞主线程 %.2fms（应 < 5ms）" % (label, elapsed_ms),
                )

        # 列表移除应在主线程即时完成
        self.assertEqual(len(vapp.controller.channels), 1)
        release_evt.set()

    def test_source_switch_coalescing_and_stale_channel_ignored(self) -> None:
        vapp = self._make_viewer_app(
            [
                {"name": "主房", "addr": "127.0.0.1:5701"},
                {"name": "二房", "addr": "127.0.0.1:5702"},
            ]
        )
        ch0 = vapp.controller.channels[0]
        started = threading.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)
        calls: list[str] = []

        def _fake_switch(src: str) -> bool:
            calls.append(src)
            if len(calls) == 1:
                started.set()
                gate.wait(timeout=1.0)
            ch0.watch_source = src
            return True

        ch0.switch_source = _fake_switch  # type: ignore[method-assign]

        # 连续点击三个源：第一个进入执行，后两个合并，仅最后一个更新 UI
        vapp._on_select_source("peer:1")
        self.assertTrue(started.wait(timeout=1.0))
        vapp._on_select_source("peer:2")
        vapp._on_select_source("peer:3")
        gate.set()

        self.assertTrue(
            _pump_until(lambda: "peer:3" in vapp.panel._status_bar_label.text()),
            "最新切源结果未回投主线程",
        )
        self.assertEqual(calls, ["peer:1", "peer:3"])

        # 切换活跃频道后，旧频道滞后完成的切源结果应被忽略
        started2 = threading.Event()
        gate2 = threading.Event()
        self.addCleanup(gate2.set)

        def _slow_switch(src: str) -> bool:
            started2.set()
            gate2.wait(timeout=1.0)
            ch0.watch_source = src
            return True

        ch0.switch_source = _slow_switch  # type: ignore[method-assign]
        vapp._on_select_source("peer:9")
        self.assertTrue(started2.wait(timeout=1.0))

        vapp._on_select_channel(1)
        self.assertIn("二房", vapp.panel._status_bar_label.text())
        gate2.set()
        _pump_until(lambda: id(ch0) not in vapp._source_switch_in_flight)
        QApplication.processEvents()
        self.assertNotIn("peer:9", vapp.panel._status_bar_label.text())

    def test_double_share_toggle_guarded_and_error_surfaces_on_main_thread(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        active = vapp.controller.active_channel
        assert active is not None

        entered = threading.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)
        call_count = 0

        def _blocking_share(_enabled: bool) -> tuple[bool, str]:
            nonlocal call_count
            call_count += 1
            entered.set()
            gate.wait(timeout=1.0)
            raise RuntimeError("共享编码器不可用")

        active.set_share = _blocking_share  # type: ignore[method-assign]

        vapp._on_toggle_share(True)
        self.assertTrue(entered.wait(timeout=1.0))
        self.assertFalse(vapp.panel._share_btn.isEnabled())

        # 在途期间重复点击不得并发调用 set_share
        vapp._on_toggle_share(True)
        vapp._on_toggle_share(False)
        self.assertEqual(call_count, 1)

        gate.set()
        self.assertTrue(
            _pump_until(lambda: "share_toggle" not in vapp._in_flight_actions),
            "共享切换完成信号未回投主线程",
        )
        self.assertTrue(vapp.panel._share_btn.isEnabled())
        self.assertTrue(vapp.panel._status_bar_label.is_error())
        self.assertIn("共享编码器不可用", vapp.panel._status_bar_label.text())

    def test_host_console_toggle_frp_async_latency_guard_and_error(self) -> None:
        started = threading.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)
        state = {"running": False, "start_calls": 0, "stop_calls": 0}

        frp = MagicMock()
        frp.is_running.side_effect = lambda: state["running"]

        def _slow_start() -> tuple[bool, str]:
            state["start_calls"] += 1
            started.set()
            gate.wait(timeout=1.0)
            state["running"] = True
            return True, "frpc 已启动（隧道: 1001）"

        def _slow_stop() -> str:
            state["stop_calls"] += 1
            started.set()
            gate.wait(timeout=1.0)
            state["running"] = False
            raise RuntimeError("停止超时")

        frp.start.side_effect = _slow_start
        frp.stop.side_effect = _slow_stop

        rt = _FakeHostRuntime(frp)
        win = HostConsoleWindow(runtime=rt, monitors=["0: 全部屏幕 (1920x1080)"])  # type: ignore[arg-type]
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(win.close)

        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            # 1) 启动隧道：主线程 < 5ms 返回，进入忙碌态并拦截重复点击
            t0 = time.perf_counter()
            win._on_toggle_frp()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 5.0)
            self.assertTrue(started.wait(timeout=1.0))
            self.assertFalse(win._frp_toggle_btn.isEnabled())

            win._on_toggle_frp()
            self.assertEqual(state["start_calls"], 1)

            gate.set()
            self.assertTrue(_pump_until(lambda: not win._frp_toggle_in_flight))
            self.assertTrue(win._frp_toggle_btn.isEnabled())
            self.assertEqual(win._frp_toggle_btn.text(), "停止隧道")
            self.assertIn("1001", win._status_lbl.text())

            # 2) 停止隧道抛异常：主线程 < 5ms 返回，异常回传主线程状态栏
            started.clear()
            gate.clear()
            t1 = time.perf_counter()
            win._on_toggle_frp()
            elapsed_stop_ms = (time.perf_counter() - t1) * 1000.0
            self.assertLess(elapsed_stop_ms, 5.0)
            self.assertTrue(started.wait(timeout=1.0))

            win._on_toggle_frp()
            self.assertEqual(state["stop_calls"], 1)

            gate.set()
            self.assertTrue(_pump_until(lambda: not win._frp_toggle_in_flight))
            self.assertTrue(win._frp_toggle_btn.isEnabled())
            self.assertTrue(win._status_lbl.is_error())
            self.assertIn("停止超时", win._status_lbl.text())


if __name__ == "__main__":
    unittest.main()
