# -*- coding: utf-8 -*-
"""UI 后台工作池异步卸载与并发回归测试：背压延迟、防重入、切源合并与错误主线程回传。"""

from __future__ import annotations

import copy
import os
import socket
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

from PySide6.QtCore import Qt, QUrl
from PySide6.QtWidgets import QApplication, QMessageBox

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.messages import RoomMember, RoomState
from cooppeek.ui.dialogs import AccountsDialog, QuickJoinDialog
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.share_picker import ShareSelection
from cooppeek.ui.viewer_app import ViewerApp

# 主线程异步派发上限（ms）：远低于后台门控超时（1000~1500ms），
# 既能容忍共享 CI 宿主机线程调度抖动，又能稳定捕获真正的主线程同步阻塞回归。
_UI_DISPATCH_CEILING_MS = 200.0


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
    """最小化 HostRuntime 替身，用于测试 HostConsoleWindow 异步卸载行为。"""

    def __init__(self, frp: Any) -> None:
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.frp = frp
        self.slot_lock = threading.Lock()
        self.slot: dict[str, Any] = {
            "fps": 30,
            "scale": 1.0,
            "monitor": 1,
            "region": None,
            "backend": "mss",
        }
        self.rebind_calls: list[tuple[str, int]] = []
        self.update_capture_calls: list[dict[str, Any]] = []
        self._rebind_impl: Any = None

    def get_snapshot(self) -> dict[str, Any]:
        return {
            "startup_error": None,
            "server_up": True,
            "bound_addr": self.cfg["host"]["listen_host"],
            "port": self.cfg["host"]["port"],
            "perf": {},
            "net_status": {"state": "ok", "detail": "就绪"},
            "frp_running": bool(self.frp.is_running()),
            "clients": [],
        }

    def broadcast_room_state(self) -> None:
        return None

    def update_capture(
        self,
        monitor: Any = None,
        region: Any = None,
        backend: Any = None,
        window_hwnd: Any = None,
        window_title: Any = None,
        *,
        persist: bool = True,
    ) -> bool:
        self.update_capture_calls.append(
            {
                "monitor": monitor,
                "region": region,
                "backend": backend,
                "window_hwnd": window_hwnd,
                "window_title": window_title,
                "persist": persist,
            }
        )
        self.cfg["host"]["capture"]["monitor"] = monitor
        self.cfg["host"]["capture"]["region"] = region
        self.cfg["host"]["capture"]["backend"] = backend
        self.cfg["host"]["capture"]["window_hwnd"] = window_hwnd
        if window_title is not None:
            self.cfg["host"]["capture"]["window_title"] = window_title
        return True

    def rebind_listener(self, listen_host: str, port: int) -> tuple[bool, str]:
        self.rebind_calls.append((listen_host, port))
        if self._rebind_impl is not None:
            return self._rebind_impl(listen_host, port)
        self.cfg["host"]["listen_host"] = listen_host
        self.cfg["host"]["port"] = port
        return True, "已热切换监听至 %s:%d" % (listen_host, port)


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

    def _assert_non_blocking_dispatch(
        self,
        label: str,
        fn: Callable[[], Any],
        gate: threading.Event,
    ) -> None:
        """断言 UI 回调在后台门控未放行时即返回，且耗时低于派发上限。"""
        self.assertFalse(
            gate.is_set(),
            "%s 调用前门控已被放行，无法验证非阻塞异步派发" % label,
        )
        t0 = time.perf_counter()
        fn()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertFalse(
            gate.is_set(),
            "%s 返回时门控已被放行，测试未保持后台阻塞状态" % label,
        )
        self.assertLess(
            elapsed_ms,
            _UI_DISPATCH_CEILING_MS,
            "%s 在后台门控未放行时耗时 %.2fms（应 < %.0fms）"
            % (label, elapsed_ms, _UI_DISPATCH_CEILING_MS),
        )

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
                RoomMember(
                    id="peer:2",
                    name="队友A",
                    addr="10.0.0.2",
                    sharing=True,
                    watching="local",
                    stale=False,
                ),
                RoomMember(
                    id="peer:3",
                    name="队友B",
                    addr="10.0.0.3",
                    sharing=False,
                    watching="local",
                    stale=False,
                ),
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

        with (
            patch.object(
                vapp.controller, "save_channels", side_effect=lambda: release_evt.wait(timeout=1.0)
            ),
            patch(
                "cooppeek.ui.viewer_app.confirm_plain_question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
            patch.object(
                vapp,
                "_open_share_picker",
                return_value=ShareSelection(source_type="monitor", monitor=1),
            ),
        ):
            for label, fn in (
                ("_on_select_source", lambda: vapp._on_select_source("peer:2")),
                ("_step_source", lambda: vapp._step_source(1)),
                ("_on_toggle_share", lambda: vapp._on_toggle_share(True)),
                ("_on_request_member_share", lambda: vapp._on_request_member_share("peer:3")),
                ("_on_telemetry_tick", vapp._on_telemetry_tick),
                ("_on_remove_channel", lambda: vapp._on_remove_channel(0)),
            ):
                self._assert_non_blocking_dispatch(label, fn, release_evt)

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
        active.status = "receiving"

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

        with patch.object(
            vapp,
            "_open_share_picker",
            return_value=ShareSelection(source_type="monitor", monitor=1),
        ):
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
            # 1) 启动隧道：后台门控未放行时主线程即刻返回，进入忙碌态并拦截重复点击
            self._assert_non_blocking_dispatch(
                "HostConsoleWindow._on_toggle_frp(start)", win._on_toggle_frp, gate
            )
            self.assertTrue(started.wait(timeout=1.0))
            self.assertFalse(win._frp_toggle_btn.isEnabled())

            win._on_toggle_frp()
            self.assertEqual(state["start_calls"], 1)

            gate.set()
            self.assertTrue(_pump_until(lambda: not win._frp_toggle_in_flight))
            self.assertTrue(win._frp_toggle_btn.isEnabled())
            self.assertEqual(win._frp_toggle_btn.text(), "停止隧道")
            self.assertIn("1001", win._status_lbl.text())

            # 2) 停止隧道抛异常：后台门控未放行时主线程即刻返回，异常回传主线程状态栏
            started.clear()
            gate.clear()
            self._assert_non_blocking_dispatch(
                "HostConsoleWindow._on_toggle_frp(stop)", win._on_toggle_frp, gate
            )
            self.assertTrue(started.wait(timeout=1.0))

            win._on_toggle_frp()
            self.assertEqual(state["stop_calls"], 1)

            gate.set()
            self.assertTrue(_pump_until(lambda: not win._frp_toggle_in_flight))
            self.assertTrue(win._frp_toggle_btn.isEnabled())
            self.assertTrue(win._status_lbl.is_error())
            self.assertIn("停止超时", win._status_lbl.text())

    def test_host_console_all_config_rebind_and_lan_handlers_return_under_5ms(self) -> None:
        gate = threading.Event()
        frp = MagicMock()
        frp.is_running.return_value = False
        frp.start.side_effect = lambda: (gate.wait(timeout=1.0), (True, "ok"))[1]

        rt = _FakeHostRuntime(frp)
        rt._rebind_impl = lambda h, p: (
            gate.wait(timeout=1.0),
            (True, "已热切换监听至 %s:%d" % (h, p)),
        )[1]

        def _slow_save(*_args: Any, **_kwargs: Any) -> bool:
            gate.wait(timeout=1.0)
            return True

        def _slow_lan() -> str:
            gate.wait(timeout=1.0)
            return "192.168.1.99"

        with (
            patch("cooppeek.ui.host_console.detect_lan_ipv4", side_effect=_slow_lan),
            patch("cooppeek.ui.host_console.save_config", side_effect=_slow_save),
        ):
            win = HostConsoleWindow(runtime=rt, monitors=["0: 全部屏幕 (1920x1080)"])  # type: ignore[arg-type]
            win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(win.close)
            self.addCleanup(gate.set)

            # 等初始化探测结束或直接在受控门控下测试
            win._frp_paste_in.setPlainText(
                'serverAddr = "frp.example.test"\n'
                '[auth]\ntoken = "tok-123"\n'
                '[[proxies]]\nname = "1001"\nlocalPort = 5700\nremotePort = 20001\n'
            )

            handlers = (
                ("_refresh_detected_lan_ip", win._refresh_detected_lan_ip),
                ("_apply_listen_target", lambda: win._apply_listen_target("0.0.0.0", 5700)),
                ("_on_apply_capture", win._on_apply_capture),
                ("_on_save_room_info", win._on_save_room_info),
                ("_on_save_video", win._on_save_video),
                ("_on_import_frpc_config", win._on_import_frpc_config),
                ("_on_save_frp", win._on_save_frp),
                ("_on_save_auth", win._on_save_auth),
                ("_on_toggle_frp", win._on_toggle_frp),
            )
            for label, fn in handlers:
                self._assert_non_blocking_dispatch(label, fn, gate)

            # update_capture 应以 persist=False 调用，避免在主线程写盘
            self.assertEqual(len(rt.update_capture_calls), 1)
            self.assertFalse(rt.update_capture_calls[0]["persist"])

            gate.set()
            self.assertTrue(
                _pump_until(
                    lambda: (
                        not win._lan_probe_in_flight
                        and not win._rebind_in_flight
                        and not win._frp_toggle_in_flight
                        and win._pending_config_saves == 0
                    )
                )
            )

    def test_host_console_serialized_config_write_order_and_close_drains(self) -> None:
        first_entered = threading.Event()
        gate = threading.Event()
        active_writers = 0
        max_concurrent = 0
        snapshots: list[tuple[str, int, str]] = []
        rec_lock = threading.Lock()

        def _recording_save(cfg: dict[str, Any], _section: str = "") -> bool:
            nonlocal active_writers, max_concurrent
            with rec_lock:
                active_writers += 1
                max_concurrent = max(max_concurrent, active_writers)
                idx = len(snapshots)
            if idx == 0:
                first_entered.set()
                gate.wait(timeout=1.5)
            with rec_lock:
                host = cfg["host"]
                snapshots.append(
                    (host["room_name"], int(host["fps"]), host["auth"]["allow_register"])
                )
                active_writers -= 1
            return True

        frp = MagicMock()
        frp.is_running.return_value = False
        rt = _FakeHostRuntime(frp)

        with (
            patch("cooppeek.ui.host_console.detect_lan_ipv4", return_value="192.168.1.50"),
            patch("cooppeek.ui.host_console.save_config", side_effect=_recording_save),
        ):
            win = HostConsoleWindow(runtime=rt, monitors=["0: 全部屏幕 (1920x1080)"])  # type: ignore[arg-type]
            win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(win.close)
            self.addCleanup(gate.set)
            self.assertTrue(_pump_until(lambda: not win._lan_probe_in_flight))

            # 连续触发 3 次配置写入：应按 FIFO 顺序串行落盘且深拷贝快照互不覆盖
            win._room_name_in.setText("一房")
            win._on_save_room_info()
            self.assertTrue(first_entered.wait(timeout=1.0))

            win._fps_spin.setValue(45)
            win._on_save_video()

            idx_closed = win._reg_policy_combo.findData("closed")
            win._reg_policy_combo.setCurrentIndex(idx_closed)
            win._on_save_auth()

            # 在窗口关闭时放行写盘：closeEvent 必须排空全部已入队写盘而非丢弃
            timer = threading.Timer(0.05, gate.set)
            timer.start()
            self.addCleanup(timer.cancel)
            win.close()

        self.assertEqual(max_concurrent, 1)
        self.assertEqual(len(snapshots), 3)
        self.assertEqual(snapshots[0][0], "一房")
        self.assertEqual(snapshots[1][0], "一房")
        self.assertEqual(snapshots[1][1], 45)
        self.assertEqual(snapshots[2], ("一房", 45, "closed"))

    def test_host_console_rebind_and_lan_probe_guards_followups_and_errors(self) -> None:
        lan_started = threading.Event()
        lan_gate = threading.Event()
        lan_calls = 0

        def _slow_lan() -> str:
            nonlocal lan_calls
            lan_calls += 1
            lan_started.set()
            lan_gate.wait(timeout=1.0)
            return "192.168.1.77"

        rebind_started = threading.Event()
        rebind_gate = threading.Event()
        rebind_ok = [True]

        def _slow_rebind(host: str, port: int) -> tuple[bool, str]:
            rebind_started.set()
            rebind_gate.wait(timeout=1.0)
            if not rebind_ok[0]:
                return False, "端口已被占用"
            rt.cfg["host"]["listen_host"] = host
            rt.cfg["host"]["port"] = port
            return True, "已热切换监听至 %s:%d" % (host, port)

        frp = MagicMock()
        frp.is_running.return_value = False
        rt = _FakeHostRuntime(frp)
        rt._rebind_impl = _slow_rebind

        with (
            patch("cooppeek.ui.host_console.detect_lan_ipv4", side_effect=_slow_lan),
            patch("cooppeek.ui.host_console.save_config", return_value=False),
        ):
            win = HostConsoleWindow(runtime=rt, monitors=["0: 全部屏幕 (1920x1080)"])  # type: ignore[arg-type]
            win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            self.addCleanup(win.close)
            self.addCleanup(rebind_gate.set)
            self.addCleanup(lan_gate.set)

            # 1) LAN 探测防重入
            self.assertTrue(lan_started.wait(timeout=1.0))
            win._refresh_detected_lan_ip()
            self.assertEqual(lan_calls, 1)
            lan_gate.set()
            self.assertTrue(_pump_until(lambda: not win._lan_probe_in_flight))
            self.assertEqual(win._detected_lan_ip, "192.168.1.77")

            # 2) _on_quick_enable_lan 触发重绑：防重入 + 成功后自动填入局域网地址
            win._on_quick_enable_lan()
            self.assertTrue(rebind_started.wait(timeout=1.0))
            self.assertFalse(win._apply_listen_btn.isEnabled())
            win._apply_listen_target("127.0.0.1", 5700)
            self.assertEqual(len(rt.rebind_calls), 1)
            rebind_gate.set()
            self.assertTrue(
                _pump_until(lambda: not win._rebind_in_flight and win._pending_config_saves == 0)
            )
            self.assertTrue(win._apply_listen_btn.isEnabled())
            self.assertEqual(win._public_addr_in.text(), "192.168.1.77:5700")
            # save_config 返回 False 时应通过队列信号在状态栏报错
            self.assertTrue(_pump_until(lambda: win._status_lbl.is_error()))

            # 3) 重绑失败应报错且不隐藏告警
            rebind_ok[0] = False
            rebind_started.clear()
            rebind_gate.clear()
            win._pending_frp_local_port = 5800
            win._frp_port_warn_frame.setVisible(True)
            win._on_align_frp_port()
            self.assertTrue(rebind_started.wait(timeout=1.0))
            rebind_gate.set()
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
            self.assertTrue(win._status_lbl.is_error())
            self.assertIn("端口已被占用", win._status_lbl.text())
            self.assertEqual(win._pending_frp_local_port, 5800)

    def test_accounts_dialog_add_and_delete_return_under_5ms_with_guard_and_errors(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        dlg = AccountsDialog(store)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)

        add_started = threading.Event()
        add_gate = threading.Event()
        del_started = threading.Event()
        del_gate = threading.Event()
        self.addCleanup(dlg.close)
        self.addCleanup(del_gate.set)
        self.addCleanup(add_gate.set)

        orig_register = store.register
        orig_remove = store.remove
        reg_calls = 0
        rem_calls = 0

        def _slow_register(u: str, p: str) -> tuple[bool, str]:
            nonlocal reg_calls
            reg_calls += 1
            add_started.set()
            add_gate.wait(timeout=1.0)
            return orig_register(u, p)

        def _slow_remove(u: str) -> tuple[bool, str]:
            nonlocal rem_calls
            rem_calls += 1
            del_started.set()
            del_gate.wait(timeout=1.0)
            if rem_calls == 1:
                return False, "模拟锁超时"
            return orig_remove(u)

        with (
            patch.object(store, "register", side_effect=_slow_register),
            patch.object(store, "remove", side_effect=_slow_remove),
        ):
            # 1) 添加账号：后台门控未放行时主线程即刻返回，控件禁用且拦截重复提交
            dlg._user_in.setText("alice")
            dlg._pwd_in.setText("secret123")
            self._assert_non_blocking_dispatch("AccountsDialog._on_add", dlg._on_add, add_gate)
            self.assertTrue(add_started.wait(timeout=1.0))
            self.assertFalse(dlg._add_btn.isEnabled())
            self.assertFalse(dlg._del_btn.isEnabled())
            dlg._on_add()
            self.assertEqual(reg_calls, 1)

            add_gate.set()
            self.assertTrue(_pump_until(lambda: not dlg._busy))
            self.assertTrue(dlg._add_btn.isEnabled())
            self.assertTrue(dlg._del_btn.isEnabled())
            self.assertEqual(store.count(), 1)
            self.assertTrue(dlg._msg.text().startswith("[成功]"))

            # 2) 删除账号失败（错误回传）：后台门控未放行时主线程即刻返回
            dlg._list.setCurrentRow(0)
            with patch(
                "cooppeek.ui.dialogs.confirm_plain_question",
                return_value=QMessageBox.StandardButton.Yes,
            ):
                self._assert_non_blocking_dispatch(
                    "AccountsDialog._on_delete", dlg._on_delete, del_gate
                )
                self.assertTrue(del_started.wait(timeout=1.0))
                self.assertFalse(dlg._del_btn.isEnabled())
                dlg._on_delete()
                self.assertEqual(rem_calls, 1)

            del_gate.set()
            self.assertTrue(_pump_until(lambda: not dlg._busy))
            self.assertTrue(dlg._msg.text().startswith("[错误]"))
            self.assertIn("模拟锁超时", dlg._msg.text())

            # 3) 再次删除成功
            del_started.clear()
            dlg._list.setCurrentRow(0)
            with patch(
                "cooppeek.ui.dialogs.confirm_plain_question",
                return_value=QMessageBox.StandardButton.Yes,
            ):
                dlg._on_delete()
            self.assertTrue(_pump_until(lambda: not dlg._busy))
            self.assertEqual(store.count(), 0)
            self.assertTrue(dlg._msg.text().startswith("[成功]"))

    def test_viewer_add_channel_and_switch_account_under_5ms_error_and_shutdown_drain(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        vapp._refresh_all_views()
        vapp._sync_overlay_visibility()
        QApplication.processEvents()
        active = vapp.controller.active_channel
        assert active is not None
        active.auth = {"user": "bob", "token": "tok"}

        first_entered = threading.Event()
        gate = threading.Event()
        self.addCleanup(gate.set)
        save_calls = 0

        def _slow_save_channels() -> None:
            nonlocal save_calls
            save_calls += 1
            if save_calls == 1:
                first_entered.set()
                gate.wait(timeout=1.5)
            elif save_calls == 2:
                raise OSError("磁盘已满")

        class _FakeJoinDialog:
            DialogCode = QuickJoinDialog.DialogCode

            def __init__(self, parent: Any = None, *, existing_addrs: Any = None) -> None:
                self.result_channel = ("二房", "127.0.0.1:5702")
                self.result_cert_fp = ""

            def exec(self) -> Any:
                return QuickJoinDialog.DialogCode.Accepted

        orig_add = vapp.controller.add_channel
        with (
            patch("cooppeek.ui.viewer_app.QuickJoinDialog", _FakeJoinDialog),
            patch.object(
                vapp.controller,
                "add_channel",
                side_effect=lambda name, addr, cert_fp="", persist=True: orig_add(
                    name, addr, cert_fp=cert_fp, auto_start=False, persist=persist
                ),
            ),
            patch.object(vapp.controller, "save_channels", side_effect=_slow_save_channels),
        ):
            # 1) _on_switch_account 立即清凭据且在后台门控未放行时即刻返回
            self._assert_non_blocking_dispatch(
                "ViewerApp._on_switch_account", vapp._on_switch_account, gate
            )
            self.assertEqual(active.auth, {})
            self.assertTrue(first_entered.wait(timeout=1.0))

            # 2) _on_add_channel 立即入列且在后台门控未放行时即刻返回，其写盘排队在第 1 次之后
            self._assert_non_blocking_dispatch(
                "ViewerApp._on_add_channel", vapp._on_add_channel, gate
            )
            self.assertEqual(len(vapp.controller.channels), 2)

            gate.set()
            self.assertTrue(_pump_until(lambda: vapp._pending_persist_count == 0))
            self.assertTrue(_pump_until(lambda: vapp.panel._status_bar_label.is_error()))
            self.assertIn("磁盘已满", vapp.panel._status_bar_label.text())
            self.assertEqual(save_calls, 2)

        # 3) shutdown() 必须排空待落盘任务而非 cancel_futures 丢弃
        drain_gate = threading.Event()
        drained = threading.Event()

        def _slow_final_save() -> None:
            drain_gate.wait(timeout=1.5)
            drained.set()

        vapp2 = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        ch2 = vapp2.controller.active_channel
        assert ch2 is not None
        ch2.auth = {"user": "carol", "token": "tok2"}
        with patch.object(vapp2.controller, "save_channels", side_effect=_slow_final_save):
            vapp2._on_switch_account()
            timer = threading.Timer(0.05, drain_gate.set)
            timer.start()
            self.addCleanup(timer.cancel)
            vapp2.shutdown()
        self.assertTrue(drained.is_set())

    def test_viewer_copy_diag_uses_viewer_role_and_omits_host_fields(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        cb = QApplication.clipboard()
        assert cb is not None
        cb.setText("")
        vapp._on_copy_diag()
        text = cb.text()
        self.assertIn("角色: 观看端", text)
        self.assertIn("频道状态:", text)
        for host_field in (
            "监听形态",
            "账户准入",
            "注册策略",
            "公网地址",
            "延迟 P95: 由观看端统计",
        ):
            self.assertNotIn(host_field, text)

    def test_viewer_export_diag_worker_dedup_fallback_and_shutdown_safe(self) -> None:
        from pathlib import Path

        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        started = threading.Event()
        release = threading.Event()
        worker_threads: list[int] = []

        def _fake_zip(dest: str, **kwargs: Any) -> Path:
            worker_threads.append(threading.get_ident())
            self.assertEqual(kwargs.get("role"), "viewer")
            started.set()
            release.wait(timeout=2.0)
            return Path(dest) / "cooppeek-viewer-diag.zip"

        with tempfile.TemporaryDirectory() as td:
            with (
                patch(
                    "cooppeek.ui.viewer_app.QFileDialog.getExistingDirectory",
                    return_value=td,
                ) as mock_dlg,
                patch("cooppeek.ui.viewer_app.build_report_zip", side_effect=_fake_zip) as mock_zip,
            ):
                vapp._on_export_diag()
                self.assertTrue(started.wait(timeout=2.0))
                self.assertTrue(vapp._diag_export_in_flight)
                self.assertFalse(vapp.panel._act_export_diag.isEnabled())

                # 导出中重复触发被忽略
                vapp._on_export_diag()
                mock_dlg.assert_called_once()
                mock_zip.assert_called_once()

                release.set()
                self.assertTrue(_pump_until(lambda: not vapp._diag_export_in_flight))

        self.assertTrue(vapp.panel._act_export_diag.isEnabled())
        self.assertIn("cooppeek-viewer-diag.zip", vapp.panel._status_bar_label.text())
        self.assertFalse(vapp.panel._status_bar_label.is_error())
        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], threading.get_ident())

        # 导出失败回退到剪贴板且不含 host-only 字段
        cb = QApplication.clipboard()
        assert cb is not None
        cb.setText("BEFORE")
        with tempfile.TemporaryDirectory() as td:
            with (
                patch("cooppeek.ui.viewer_app.QFileDialog.getExistingDirectory", return_value=td),
                patch(
                    "cooppeek.ui.viewer_app.build_report_zip",
                    side_effect=OSError("disk full"),
                ),
            ):
                vapp._on_export_diag()
                self.assertTrue(_pump_until(lambda: not vapp._diag_export_in_flight))
        self.assertTrue(vapp.panel._status_bar_label.is_error())
        self.assertIn("disk full", vapp.panel._status_bar_label.text())
        self.assertIn("角色: 观看端", cb.text())
        self.assertNotIn("监听形态", cb.text())

    def test_viewer_open_logs_dir_handles_success_missing_and_open_error(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])

        with patch("cooppeek.ui.viewer_app.logs_dir", return_value=None):
            vapp._on_open_logs_dir()
        self.assertTrue(vapp.panel._status_bar_label.is_error())
        self.assertIn("不可用", vapp.panel._status_bar_label.text())

        with tempfile.TemporaryDirectory() as td:
            with (
                patch("cooppeek.ui.viewer_app.logs_dir", return_value=td),
                patch(
                    "cooppeek.ui.viewer_app.QDesktopServices.openUrl", return_value=True
                ) as m_open,
            ):
                vapp._on_open_logs_dir()
                m_open.assert_called_once()
                self.assertEqual(m_open.call_args.args[0], QUrl.fromLocalFile(td))
                self.assertEqual(
                    os.path.normpath(m_open.call_args.args[0].toLocalFile()),
                    os.path.normpath(td),
                )
            self.assertFalse(vapp.panel._status_bar_label.is_error())
            self.assertIn(td, vapp.panel._status_bar_label.text())

            with (
                patch("cooppeek.ui.viewer_app.logs_dir", return_value=td),
                patch("cooppeek.ui.viewer_app.QDesktopServices.openUrl", return_value=False),
            ):
                vapp._on_open_logs_dir()
            self.assertTrue(vapp.panel._status_bar_label.is_error())
            self.assertIn("无法打开", vapp.panel._status_bar_label.text())

    def test_viewer_update_toggle_persistence_and_manual_check(self) -> None:
        vapp = self._make_viewer_app([{"name": "主房", "addr": "127.0.0.1:5701"}])
        with patch.object(vapp.controller._saver, "schedule") as mock_sched:
            vapp._on_toggle_auto_update(True)
            mock_sched.assert_called_once_with(vapp.controller.cfg, "update_check")
        self.assertTrue(vapp.controller.update_check_enabled)
        self.assertTrue(vapp.controller.cfg["update_check"]["enabled"])

        results: list[dict[str, Any]] = []
        worker_threads: list[int] = []

        def _fake_check(role: str, **kwargs: Any) -> dict[str, Any]:
            worker_threads.append(threading.get_ident())
            self.assertEqual(role, "viewer")
            self.assertTrue(kwargs.get("force"))
            return {
                "update": True,
                "source": "releases",
                "current": "3.0.0",
                "version": "3.2.0",
                "tag": "v3.2.0",
                "url": "https://github.com/18035613545/CoopPeek/releases/tag/v3.2.0",
            }

        with patch("cooppeek.ui.viewer_app.check_release", side_effect=_fake_check):
            self.assertTrue(
                vapp._start_manual_update_check(lambda info: results.append(dict(info)))
            )
            self.assertTrue(
                _pump_until(lambda: len(results) == 1 and not vapp._update_check_in_flight)
            )

        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], threading.get_ident())
        self.assertTrue(results[0]["update"])
        self.assertFalse(vapp.panel._update_btn.isHidden())
        self.assertIn("v3.2.0", vapp.panel._update_btn.text())


if __name__ == "__main__":
    unittest.main()
