# -*- coding: utf-8 -*-
"""认证会话状态保留、内联恢复横幅与激活频道门控回归测试。"""

from __future__ import annotations

import copy
import os
import queue
import socket
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent
from PySide6.QtWidgets import QApplication

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import handle_client
from cooppeek.protocol.auth import AccountStore
from cooppeek.ui.dialogs import LoginDialog
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import get_announcer
from cooppeek.viewer.channel import Channel, ChannelSnapshot


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


class _ScriptedAuthServer:
    """真实 v3.0 认证环回服务端，支持多次重连以验证跨重连状态保留。"""

    def __init__(self, *, allow_register: str = "open") -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AccountStore(os.path.join(self._tmp.name, "accounts.json"))
        ok, msg = self.store.register("Alice", "rightpass")
        assert ok, msg

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = True
        cfg["host"]["auth"]["allow_register"] = allow_register
        cfg["host"]["room_name"] = "认证测试房"
        self.runtime = HostRuntime(cfg, accounts=self.store)

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self.port = self._srv.getsockname()[1]

        self._stop = threading.Event()
        self._th = threading.Thread(target=self._accept_loop, daemon=True)
        self._th.start()

    @property
    def addr(self) -> str:
        return "127.0.0.1:%d" % self.port

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                cli, addr = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(
                target=handle_client,
                args=(cli, addr, self.runtime),
                daemon=True,
            ).start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._th.join(timeout=1.0)
        self.runtime.shutdown()
        self._tmp.cleanup()


class _RecordingOwner:
    def __init__(self, responses: list[tuple[str, str, str] | None]) -> None:
        self.cfg: dict[str, Any] = {
            "viewer": {
                "reconnect": {"base_s": 0.1, "max_s": 30.0, "factor": 2.0},
            }
        }
        self.mainloop_ready = threading.Event()
        self.mainloop_ready.set()
        self._responses = list(responses)
        self.prompts: list[tuple[str, str, str, str]] = []
        self.prompt_ev = threading.Event()
        self.room_ev = threading.Event()
        self.status_ev = threading.Event()
        self.saved_count = 0

    def post_ui(self, fn: Any) -> None:
        fn()

    def enqueue_cred_request(
        self, channel: Channel, done: threading.Event, box: dict[str, Any]
    ) -> None:
        self.prompts.append(
            (
                channel.username or channel._last_auth_user,
                channel._auth_error_text or channel.auth_msg,
                channel._last_auth_mode,
                channel.auth_msg,
            )
        )
        self.prompt_ev.set()
        if self._responses:
            val = self._responses.pop(0)
            box["result"] = {"value": val} if val is not None else None
        else:
            box["result"] = None
        done.set()

    def notify_frame(self, channel: Any) -> None:
        pass

    def notify_status(self, channel: Any) -> None:
        self.status_ev.set()

    def notify_room_changed(self, channel: Any) -> None:
        self.room_ev.set()

    def show_panel_status(self, msg: str, error: bool = False) -> None:
        pass

    def ask_share_invite(self, channel: Any, requester: str) -> None:
        pass

    def save_channels(self) -> None:
        self.saved_count += 1


class TestAuthSessionRecovery(unittest.TestCase):
    def setUp(self) -> None:
        get_announcer().reset()

    def test_wrong_password_preserves_user_error_and_mode_across_reconnect(self) -> None:
        srv = _ScriptedAuthServer()
        self.addCleanup(srv.close)

        owner = _RecordingOwner(
            [
                ("login", "Alice", "wrongpass"),
                ("login", "Alice", "rightpass"),
            ]
        )
        ch = Channel("密码房", srv.addr, owner=owner, auto_start=True, active=True)
        self.addCleanup(ch.stop)

        self.assertTrue(owner.room_ev.wait(timeout=6.0), "第二次输入正确密码后未成功登录")
        self.assertGreaterEqual(len(owner.prompts), 2)
        second_user, second_err, second_mode, second_auth_msg = owner.prompts[1]
        self.assertEqual(second_user, "Alice")
        self.assertEqual(second_mode, "login")
        self.assertIn("用户名或密码错误", second_err)
        self.assertNotEqual(second_auth_msg, "需要登录")
        self.assertEqual(ch.status, "receiving")
        self.assertEqual(ch._auth_error_text, "")
        self.assertFalse(ch.snapshot().auth_pending)

    def test_failed_registration_preserves_register_tab_user_and_error(self) -> None:
        srv = _ScriptedAuthServer(allow_register="open")
        self.addCleanup(srv.close)

        owner = _RecordingOwner(
            [
                ("register", "Alice", "newpass123"),  # 重复用户名注册失败
                ("register", "BobNew", "newpass123"),  # 改名后注册成功
            ]
        )
        ch = Channel("注册房", srv.addr, owner=owner, auto_start=True, active=True)
        self.addCleanup(ch.stop)

        self.assertTrue(owner.room_ev.wait(timeout=6.0), "修改用户名后未完成注册")
        self.assertGreaterEqual(len(owner.prompts), 2)
        second_user, second_err, second_mode, _ = owner.prompts[1]
        self.assertEqual(second_user, "Alice")
        self.assertEqual(second_mode, "register")
        self.assertTrue(second_err.startswith("注册失败："))

    def test_login_dialog_opens_on_initial_mode_and_binds_error_target(self) -> None:
        dlg_reg = LoginDialog(
            "注册房",
            "127.0.0.1:5700",
            initial_user="Alice",
            error_text="注册失败：用户名已存在",
            initial_mode="register",
        )
        self.addCleanup(dlg_reg.close)
        self.assertEqual(dlg_reg._tabs.currentIndex(), 1)
        self.assertEqual(dlg_reg._reg_user.text(), "Alice")
        self.assertIs(dlg_reg._err.target_widget(), dlg_reg._reg_user)
        self.assertIn("注册失败：用户名已存在", dlg_reg._err.text())

        dlg_login = LoginDialog(
            "登录房",
            "127.0.0.1:5700",
            initial_user="Alice",
            error_text="用户名或密码错误（用户名区分大小写）",
            initial_mode="login",
        )
        self.addCleanup(dlg_login.close)
        self.assertEqual(dlg_login._tabs.currentIndex(), 0)
        self.assertEqual(dlg_login._login_user.text(), "Alice")
        self.assertIs(dlg_login._err.target_widget(), dlg_login._login_user)

    def test_cancel_login_then_retry_auth_wakes_immediately_without_30s_wait(self) -> None:
        srv = _ScriptedAuthServer()
        self.addCleanup(srv.close)

        owner = _RecordingOwner(
            [
                None,  # 首次取消登录，触发 30 秒冷却
                ("login", "Alice", "rightpass"),
            ]
        )
        # 故意把退避拉长到 15 秒，验证 retry_auth 能立即唤醒而不是等退避或 30 秒冷却
        owner.cfg["viewer"]["reconnect"] = {"base_s": 15.0, "max_s": 30.0, "factor": 2.0}
        ch = Channel("取消重登房", srv.addr, owner=owner, auto_start=True, active=True)
        self.addCleanup(ch.stop)

        self.assertTrue(owner.prompt_ev.wait(timeout=3.0))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and ch._prompt_blocked_until <= time.monotonic():
            time.sleep(0.02)
        self.assertGreater(ch._prompt_blocked_until, time.monotonic() + 20.0)
        self.assertEqual(ch.auth_msg, "用户取消登录")
        self.assertTrue(ch.snapshot().auth_pending)

        t0 = time.monotonic()
        owner.prompt_ev.clear()
        ch.retry_auth()
        self.assertEqual(ch._prompt_blocked_until, 0.0)
        self.assertTrue(owner.prompt_ev.wait(timeout=1.0), "点击重新登录后未在 1 秒内重新弹窗")
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertTrue(owner.room_ev.wait(timeout=4.0))

    def test_switch_account_clears_saved_dpapi_auth_disconnects_and_prompts(self) -> None:
        srv = _ScriptedAuthServer()
        self.addCleanup(srv.close)

        owner = _RecordingOwner([("login", "Alice", "rightpass")])
        ch = Channel("切号房", srv.addr, owner=owner, auto_start=True, active=True)
        self.addCleanup(ch.stop)

        self.assertTrue(owner.room_ev.wait(timeout=5.0))
        # 模拟磁盘上已有 DPAPI 凭据
        ch.auth = {"username": "Alice", "password_enc": "fake-dpapi-blob"}
        saved_before = owner.saved_count

        owner.prompt_ev.clear()
        ch.switch_account()

        self.assertEqual(ch.auth, {})
        self.assertEqual(ch.username, "")
        self.assertIsNone(ch._password)
        self.assertEqual(ch._last_auth_user, "")
        self.assertEqual(ch._last_auth_mode, "login")
        self.assertEqual(ch._auth_error_text, "")
        self.assertEqual(owner.saved_count, saved_before + 1)
        self.assertTrue(owner.prompt_ev.wait(timeout=1.5), "切换账号后未立即断开并请求新凭据")
        prompt_user, _prompt_err, prompt_mode, _ = owner.prompts[-1]
        self.assertEqual(prompt_user, "")
        self.assertEqual(prompt_mode, "login")

    def test_background_channel_does_not_open_modal_and_activates_on_switch(self) -> None:
        srv = _ScriptedAuthServer()
        self.addCleanup(srv.close)

        owner = _RecordingOwner([("login", "Alice", "rightpass")])
        owner.cfg["viewer"]["reconnect"] = {"base_s": 15.0, "max_s": 30.0, "factor": 2.0}
        ch = Channel("后台房", srv.addr, owner=owner, auto_start=True, active=False)
        self.addCleanup(ch.stop)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not ch.snapshot().auth_pending:
            time.sleep(0.03)

        snap = ch.snapshot()
        self.assertTrue(snap.auth_pending)
        self.assertEqual(snap.status, "auth")
        self.assertEqual(len(owner.prompts), 0, "后台频道不得弹出模态登录框")

        # 切换到该频道后，应立即唤醒重连并弹出登录框，无需等待 15 秒退避
        t0 = time.monotonic()
        ch.set_active(True)
        self.assertTrue(owner.prompt_ev.wait(timeout=1.5), "切换到待认证频道后未立即发起登录")
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertTrue(owner.room_ev.wait(timeout=4.0))

    def test_viewer_app_gates_queued_inactive_channel_and_passes_preserved_state(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [
            {"name": "主房", "addr": "127.0.0.1:5701"},
            {"name": "副房", "addr": "127.0.0.1:5702"},
        ]
        app = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        self.addCleanup(app.shutdown)
        app.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)

        active_ch = app.controller.channels[0]
        bg_ch = app.controller.channels[1]
        self.assertTrue(active_ch.is_active)
        self.assertFalse(bg_ch.is_active)

        # 1. 后台频道即使已入队，也必须被门控延迟且不弹窗
        bg_done = threading.Event()
        bg_box: dict[str, Any] = {}
        app.controller.cred_requests.put((bg_ch, bg_done, bg_box))

        # 2. 激活频道随后入队，应携带保留的 _last_auth_user / _auth_error_text / _last_auth_mode
        active_ch.username = ""
        active_ch._last_auth_user = "Alice"
        active_ch._auth_error_text = "注册失败：用户名已存在"
        active_ch._last_auth_mode = "register"
        active_ch.auth_msg = "需要登录"
        act_done = threading.Event()
        act_box: dict[str, Any] = {}
        app.controller.cred_requests.put((active_ch, act_done, act_box))

        captured: list[dict[str, Any]] = []

        class _FakeLoginDialog:
            DialogCode = LoginDialog.DialogCode

            def __init__(self, name: str, addr: str, **kwargs: Any) -> None:
                captured.append({"name": name, "addr": addr, **kwargs})
                self.result_creds = ("register", "Alice2", "pwd")

            def exec(self) -> int:
                return int(LoginDialog.DialogCode.Accepted)

        with patch("cooppeek.ui.viewer_app.LoginDialog", _FakeLoginDialog):
            app._process_cred_requests()

        self.assertTrue(bg_done.is_set())
        self.assertEqual(bg_box.get("result"), {"deferred": True})
        self.assertTrue(bg_ch.snapshot().auth_pending)

        self.assertTrue(act_done.is_set())
        self.assertEqual(act_box.get("result"), {"value": ("register", "Alice2", "pwd")})
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["name"], "主房")
        self.assertEqual(captured[0]["initial_user"], "Alice")
        self.assertEqual(captured[0]["error_text"], "注册失败：用户名已存在")
        self.assertEqual(captured[0]["initial_mode"], "register")

        # 队列应已清空
        with self.assertRaises(queue.Empty):
            app.controller.cred_requests.get_nowait()

    def test_viewer_panel_auth_banner_rail_badge_and_accessibility(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        recorded: list[tuple[object, QAccessible.Event]] = []

        def _fake_update(ev: QAccessibleEvent) -> None:
            recorded.append((ev.object(), ev.type()))

        retry_hits: list[bool] = []
        switch_hits: list[bool] = []
        panel.sig_retry_auth.connect(lambda: retry_hits.append(True))
        panel.sig_switch_account.connect(lambda: switch_hits.append(True))

        snap_ok = ChannelSnapshot(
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
            room_name="小队",
            member_count=2,
            username="Alice",
            has_saved_auth=True,
        )
        snap_bg_auth = ChannelSnapshot(
            name="密码房",
            addr="127.0.0.1:5702",
            status="auth",
            auth_msg="需要登录",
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
            room_name="",
            member_count=0,
            auth_pending=True,
            auth_error="用户名或密码错误（用户名区分大小写）",
        )

        with patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update):
            # 激活主房时：不显示认证横幅、显示顶栏切换账号按钮、后台密码房图标显示认证徽章
            panel.set_channels([snap_ok, snap_bg_auth], 0)
            self.assertTrue(panel.auth_banner.isHidden())
            self.assertFalse(panel._switch_account_btn.isHidden())
            self.assertTrue(panel._rail_buttons[0]._auth_badge.isHidden())
            self.assertFalse(panel._rail_buttons[1]._auth_badge.isHidden())
            self.assertIn("需要登录", panel._rail_buttons[1]._btn.accessibleName())

            # 已登录频道点击顶栏「切换账号」触发 sig_switch_account
            panel._switch_account_btn.click()
            self.assertEqual(len(switch_hits), 1)

            # 切到待认证频道时：显示内联认证横幅并播报无障碍告警
            panel.set_channels([snap_ok, snap_bg_auth], 1)
            self.assertFalse(panel.auth_banner.isHidden())
            self.assertTrue(panel._switch_account_btn.isHidden())
            self.assertIn("用户名或密码错误", panel.auth_banner.message_text())
            self.assertIn((panel.auth_banner, QAccessible.Event.Alert), recorded)

            # 点击横幅「重新登录」和「切换账号」分别发射对应信号
            panel.auth_banner.retry_btn.click()
            panel.auth_banner.switch_btn.click()
            self.assertEqual(len(retry_hits), 1)
            self.assertEqual(len(switch_hits), 2)


if __name__ == "__main__":
    unittest.main()
