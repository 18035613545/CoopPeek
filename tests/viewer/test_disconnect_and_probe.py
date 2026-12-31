# -*- coding: utf-8 -*-
"""断线原因分类、内联重连横幅、立即重连信号与 PROBE 注册策略回归测试。"""

from __future__ import annotations

import copy
import os
import socket
import ssl
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QAccessibleEvent, QTextDocument
from PySide6.QtWidgets import QApplication

from cooppeek.core.constants import DEFAULT_CONFIG, PROTOCOL_VERSION
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import handle_client
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.framing import client_handshake, recv_msg, send_msg, server_handshake
from cooppeek.protocol.messages import Act, auth_result_body
from cooppeek.protocol.tls import (
    build_server_ssl_context,
    ensure_host_certificate,
    wrap_server_socket,
)
from cooppeek.ui.dialogs import LoginDialog
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import get_announcer, plain_tooltip
from cooppeek.viewer.channel import Channel, ChannelSnapshot, classify_disconnect_error


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


def _find_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _TestHostServer:
    """轻量环回共享端，用于验证 PROBE 注册策略与真实重连恢复。"""

    def __init__(
        self,
        *,
        auth_enabled: bool = True,
        allow_register: str = "bootstrap",
        seed_user: tuple[str, str] | None = None,
    ) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store: AccountStore | None = None
        if auth_enabled:
            self.store = AccountStore(os.path.join(self._tmp.name, "accounts.json"))
            if seed_user is not None:
                ok, msg = self.store.register(seed_user[0], seed_user[1])
                assert ok, msg

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = auth_enabled
        cfg["host"]["auth"]["required"] = auth_enabled
        cfg["host"]["auth"]["allow_register"] = allow_register
        cfg["host"]["room_name"] = "策略测试房"
        self.runtime = HostRuntime(cfg, accounts=self.store)

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self.port = int(self._srv.getsockname()[1])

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


class _LegacyProbeServer:
    """模拟旧版 v3.0 共享端：PROBE 响应不包含 allow_register / register_reason 字段。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        cert_path, key_path, _fp = ensure_host_certificate(self._tmp.name)
        self._ssl_ctx = build_server_ssl_context(cert_path, key_path)

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self._srv.settimeout(0.2)
        self.port = int(self._srv.getsockname()[1])
        self._stop = threading.Event()
        self._th = threading.Thread(target=self._accept_loop, daemon=True)
        self._th.start()

    @property
    def addr(self) -> str:
        return "127.0.0.1:%d" % self.port

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                cli, _addr = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_one, args=(cli,), daemon=True).start()

    def _handle_one(self, cli: socket.socket) -> None:
        tls_sock: socket.socket | None = None
        try:
            tls_sock = wrap_server_socket(cli, self._ssl_ctx, timeout=5.0)
            server_handshake(tls_sock, deadline=time.monotonic() + 5.0)
            msg = recv_msg(tls_sock, deadline=time.monotonic() + 5.0)
            if msg.get("action") == Act.PROBE:
                send_msg(tls_sock, auth_result_body(False, "需要登录"))
        except Exception:
            pass
        finally:
            try:
                (tls_sock or cli).close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._th.join(timeout=1.0)
        self._tmp.cleanup()


class _MinimalOwner:
    def __init__(self, *, backoff_base: float = 15.0) -> None:
        self.cfg: dict[str, Any] = {
            "viewer": {
                "reconnect": {"base_s": backoff_base, "max_s": 30.0, "factor": 2.0},
            }
        }
        self.mainloop_ready = threading.Event()
        self.mainloop_ready.set()
        self.statuses: list[str] = []
        self.status_ev = threading.Event()
        self.prompt_ev = threading.Event()
        self.recorded_allow_register: list[tuple[bool, str]] = []

    def post_ui(self, fn: Any) -> None:
        fn()

    def enqueue_cred_request(
        self, channel: Channel, done: threading.Event, box: dict[str, Any]
    ) -> None:
        self.recorded_allow_register.append((channel.allow_register, channel.register_reason))
        self.prompt_ev.set()
        box["result"] = None
        done.set()

    def notify_frame(self, channel: Any) -> None:
        pass

    def notify_status(self, channel: Channel) -> None:
        self.statuses.append(channel.status)
        self.status_ev.set()

    def notify_room_changed(self, channel: Any) -> None:
        pass

    def show_panel_status(self, msg: str, error: bool = False) -> None:
        pass

    def ask_share_invite(self, channel: Any, requester: str) -> None:
        pass

    def save_channels(self) -> None:
        pass


class TestDisconnectClassificationAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        get_announcer().reset()

    def test_classify_disconnect_error_covers_all_categories_and_clamps(self) -> None:
        code, reason = classify_disconnect_error(ConnectionRefusedError("refused"))
        self.assertEqual(code, "refused")
        self.assertIn("拒绝", reason)

        code, reason = classify_disconnect_error(TimeoutError("timed out"))
        self.assertEqual(code, "timeout")
        self.assertIn("超时", reason)

        code, reason = classify_disconnect_error(socket.gaierror(11001, "getaddrinfo failed"))
        self.assertEqual(code, "dns")
        self.assertIn("解析", reason)

        code, reason = classify_disconnect_error(ssl.SSLError("WRONG_VERSION_NUMBER"))
        self.assertEqual(code, "tls")
        self.assertIn("TLS", reason)

        code, reason = classify_disconnect_error(ssl.SSLError("The handshake operation timed out"))
        self.assertEqual(code, "timeout")

        code, reason = classify_disconnect_error(
            ConnectionError("timeout · TLS 已通但 CP03 握手未响应")
        )
        self.assertEqual(code, "handshake")
        self.assertIn("握手", reason)

        for eof_exc in (
            ConnectionResetError("reset"),
            BrokenPipeError("broken"),
            EOFError("eof"),
            ConnectionError("连接关闭"),
        ):
            code, reason = classify_disconnect_error(eof_exc)
            self.assertEqual(code, "eof")
            self.assertIn("关闭", reason)

        code, reason = classify_disconnect_error(ConnectionError("5 秒未收到数据，连接停滞"))
        self.assertEqual(code, "idle")
        self.assertIn("连接停滞", reason)

        code, reason = classify_disconnect_error(ValueError("bad port"))
        self.assertEqual(code, "invalid_addr")
        self.assertIn("地址", reason)

        long_multiline = "line1\nline2\r\x07" + ("A" * 300)
        code, reason = classify_disconnect_error(OSError(long_multiline))
        self.assertEqual(code, "network")
        self.assertNotIn("\n", reason)
        self.assertNotIn("\r", reason)
        self.assertLessEqual(len(reason), 200)

    def test_channel_disconnect_reason_and_immediate_wake_reconnect(self) -> None:
        unused_port = _find_unused_port()
        owner = _MinimalOwner(backoff_base=20.0)
        ch = Channel(
            "离线房",
            "127.0.0.1:%d" % unused_port,
            owner=owner,
            auto_start=True,
            active=True,
        )
        self.addCleanup(ch.stop)

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            snap = ch.snapshot()
            if snap.status == "disconnected" and snap.reconnect_at > 0.0:
                break
            time.sleep(0.02)

        snap = ch.snapshot()
        self.assertEqual(snap.status, "disconnected")
        self.assertEqual(snap.disconnect_code, "refused")
        self.assertIn("拒绝", snap.disconnect_reason)
        self.assertGreater(snap.reconnect_at, time.monotonic() + 10.0)

        # 立即重连应归零 _retry_delay 并在 1 秒内唤醒进入 connecting 状态
        owner.statuses.clear()
        t0 = time.monotonic()
        ch.wake_reconnect()
        self.assertEqual(ch._retry_delay, 0.0)
        wake_deadline = t0 + 1.0
        while time.monotonic() < wake_deadline and "connecting" not in owner.statuses:
            time.sleep(0.01)
        self.assertIn("connecting", owner.statuses, "wake_reconnect 未在 1 秒内切到 connecting")

    def test_disconnect_state_clears_on_auth_precedence_and_on_receiving(self) -> None:
        srv = _TestHostServer(auth_enabled=False)
        self.addCleanup(srv.close)

        owner = _MinimalOwner(backoff_base=0.1)
        ch = Channel("恢复房", srv.addr, owner=owner, auto_start=False, active=True)
        self.addCleanup(ch.stop)

        ch.disconnect_code = "refused"
        ch.disconnect_reason = "连接被拒绝"
        ch.reconnect_at = time.monotonic() + 15.0

        ch.mark_auth_pending("需要登录")
        snap_auth = ch.snapshot()
        self.assertEqual(snap_auth.disconnect_code, "")
        self.assertEqual(snap_auth.disconnect_reason, "")
        self.assertEqual(snap_auth.reconnect_at, 0.0)

        ch.disconnect_code = "timeout"
        ch.disconnect_reason = "连接超时"
        ch.reconnect_at = time.monotonic() + 15.0
        ch.start()

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and ch.status != "receiving":
            time.sleep(0.02)
        self.assertEqual(ch.status, "receiving")
        snap_ok = ch.snapshot()
        self.assertEqual(snap_ok.disconnect_code, "")
        self.assertEqual(snap_ok.disconnect_reason, "")
        self.assertEqual(snap_ok.reconnect_at, 0.0)

    def test_reconnect_banner_countdown_announcements_and_focus_relocation(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        reconnected: list[bool] = []
        panel.sig_reconnect.connect(lambda: reconnected.append(True))

        announced: list[tuple[object, QAccessible.Event]] = []
        orig_update = QAccessible.updateAccessibility

        def _capture(ev: QAccessibleEvent) -> None:
            announced.append((ev.object(), ev.type()))
            orig_update(ev)

        def _snap(
            status: str,
            *,
            reason: str = "",
            reconnect_at: float = 0.0,
            auth_pending: bool = False,
            auth_msg: str = "",
        ) -> ChannelSnapshot:
            return ChannelSnapshot(
                name="开黑房",
                addr="127.0.0.1:5700",
                status=status,
                auth_msg=auth_msg,
                fps=60.0 if status == "receiving" else 0.0,
                latency_ms=12.0 if status == "receiving" else 0.0,
                latency_p50=12.0,
                latency_p95=18.0,
                video_mode=status == "receiving",
                codec_name="H.264" if status == "receiving" else "—",
                watch_source="local",
                sharing=False,
                backlog_ms=0.0,
                drop_pct=0.0,
                room_name="小队",
                auth_pending=auth_pending,
                disconnect_code="refused" if reason else "",
                disconnect_reason=reason,
                reconnect_at=reconnect_at,
            )

        with patch.object(QAccessible, "updateAccessibility", side_effect=_capture):
            now = time.monotonic()
            panel.set_channels(
                [
                    _snap(
                        "disconnected",
                        reason="连接被拒绝，请确认共享端已启动",
                        reconnect_at=now + 12.0,
                    )
                ],
                0,
            )
            QApplication.processEvents()
            self.assertFalse(panel.reconnect_banner.isHidden())
            self.assertTrue(panel.auth_banner.isHidden())
            self.assertIn("连接被拒绝", panel.reconnect_banner.message_text())
            self.assertIn("秒后自动重连", panel.reconnect_banner.message_text())

            # 点击立即重连应触发 sig_reconnect
            panel.reconnect_banner.reconnect_btn.click()
            self.assertEqual(reconnected, [True])

            # 模拟 500ms 倒计时滴答：文案更新但不重复触发读屏播报
            banner_ann_before = [ev for ev in announced if ev[0] is panel.reconnect_banner]
            panel.set_channels(
                [
                    _snap(
                        "disconnected",
                        reason="连接被拒绝，请确认共享端已启动",
                        reconnect_at=now + 7.0,
                    )
                ],
                0,
            )
            QApplication.processEvents()
            self.assertIn("7 秒后自动重连", panel.reconnect_banner.message_text())
            banner_ann_after = [ev for ev in announced if ev[0] is panel.reconnect_banner]
            self.assertEqual(len(banner_ann_after), len(banner_ann_before))

            # 焦点位于重连按钮上时恢复到 receiving，应自动隐藏横幅并安全迁移焦点
            panel.reconnect_banner.reconnect_btn.setFocus(Qt.FocusReason.TabFocusReason)
            QApplication.processEvents()
            self.assertIs(panel.focusWidget(), panel.reconnect_banner.reconnect_btn)

            panel.set_channels([_snap("receiving")], 0)
            QApplication.processEvents()
            self.assertTrue(panel.reconnect_banner.isHidden())
            focused = panel.focusWidget()
            self.assertIsNotNone(focused)
            self.assertFalse(panel.reconnect_banner.isAncestorOf(focused))

    def test_viewer_app_placeholder_overlay_status_and_reconnect_slot(self) -> None:
        ch = Channel("测试房", "127.0.0.1:5700", auto_start=False)
        ch.status = "disconnected"
        ch.disconnect_reason = "连接超时，请检查网络或防火墙设置"

        dummy_app = SimpleNamespace(
            controller=SimpleNamespace(
                active_channel=ch, active_idx=0, get_snapshots=lambda: [ch.snapshot()]
            ),
            panel=MagicMock(),
            overlay=MagicMock(),
            stage=MagicMock(),
            _resolve_source_name=ViewerApp._resolve_source_name,
        )
        dummy_app.panel.isVisible.return_value = False
        dummy_app.panel.isMinimized.return_value = False
        dummy_app.stage.isVisible.return_value = True
        dummy_app.stage.isMinimized.return_value = False

        placeholder = ViewerApp._placeholder_for_channel(dummy_app, ch)  # type: ignore[arg-type]
        self.assertIn("连接超时", placeholder)

        ViewerApp._refresh_channels_and_overlay_text(dummy_app)  # type: ignore[arg-type]
        dummy_app.overlay.update_status.assert_called_once()
        status_arg = dummy_app.overlay.update_status.call_args.args[0]
        self.assertIn("连接超时", status_arg)
        self.assertTrue(dummy_app.overlay.update_status.call_args.kwargs["warn"])
        dummy_app.stage.update_status.assert_called_once_with(status_arg, "—", warn=True)

        ch.wake_reconnect = MagicMock()  # type: ignore[method-assign]
        dummy_app._refresh_all_views = MagicMock()
        ViewerApp._on_reconnect(dummy_app)  # type: ignore[arg-type]
        ch.wake_reconnect.assert_called_once_with()
        dummy_app._refresh_all_views.assert_called_once_with()

    def test_set_share_offline_is_fail_closed_and_never_auto_starts_on_reconnect(self) -> None:
        owner = _MinimalOwner()
        ch = Channel("离线共享房", "127.0.0.1:5700", owner=owner, auto_start=False)
        ch.status = "disconnected"
        ch._active_sock = None

        ok, msg = ch.set_share(True)
        self.assertFalse(ok)
        self.assertIn("尚未连接", msg)
        self.assertFalse(ch.share_enabled)
        self.assertFalse(ch.snapshot().sharing)

        # 后续重连收到 Act.CAP(multiview=True) 或触发 _share_sync_after_connect 时绝不自动开播
        c_sock, s_sock = socket.socketpair()
        self.addCleanup(c_sock.close)
        self.addCleanup(s_sock.close)
        ch._active_sock = c_sock
        with patch.object(ch, "_start_share") as mock_start:
            ch._handle_ctrl(b'{"action":"cap","multiview":true,"audio":false}')
            ch._share_sync_after_connect(c_sock)
        mock_start.assert_not_called()
        self.assertFalse(ch.share_enabled)

    def test_disconnect_while_sharing_stops_capture_clears_flag_and_notifies_user(self) -> None:
        owner = _MinimalOwner()
        notices: list[tuple[str, bool]] = []
        owner.show_panel_status = lambda msg, error=False: notices.append((msg, error))  # type: ignore[method-assign]

        ch = Channel("共享断线房", "127.0.0.1:5700", owner=owner, auto_start=False)
        fake_sess = MagicMock()
        fake_sess.alive = True
        ch._share = fake_sess
        ch.share_enabled = True
        ch._running = True

        def _fail_connect(_host: str, _port: int) -> socket.socket:
            # 模拟连接断线后进入 finally 清理（随后 _wait_reconnect 退出循环）
            raise ConnectionResetError("peer reset")

        with (
            patch.object(ch, "_open_and_handshake", side_effect=_fail_connect),
            patch.object(ch, "_wait_reconnect", return_value=True),
        ):
            ch._receiver_loop()

        fake_sess.stop.assert_called_once_with()
        self.assertFalse(ch.share_enabled)
        self.assertFalse(ch.snapshot().sharing)
        self.assertTrue(
            any("屏幕共享已自动停止" in msg and err for msg, err in notices),
            "断线停止活跃共享时未通知用户：%r" % (notices,),
        )

    def test_viewer_panel_disables_share_dock_offline_with_hint_and_focus_relocation(self) -> None:
        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)
        panel.show()
        panel.activateWindow()
        QApplication.processEvents()

        def _snap(status: str, *, reason: str = "", reconnect_at: float = 0.0) -> ChannelSnapshot:
            return ChannelSnapshot(
                name="开黑小队 A",
                addr="192.168.1.42:5566",
                status=status,
                auth_msg="",
                fps=60.0 if status == "receiving" else 0.0,
                latency_ms=14.0 if status == "receiving" else 0.0,
                latency_p50=14.0,
                latency_p95=20.0,
                video_mode=status == "receiving",
                codec_name="H.264" if status == "receiving" else "—",
                watch_source="local",
                sharing=False,
                backlog_ms=0.0,
                drop_pct=0.0,
                room_name="开黑小队 A",
                disconnect_code="idle" if reason else "",
                disconnect_reason=reason,
                reconnect_at=reconnect_at,
            )

        # 1. 连接中：禁用共享按钮并展示离线提示
        panel.set_channels([_snap("connecting")], 0)
        QApplication.processEvents()
        self.assertFalse(panel._share_btn.isEnabled())
        self.assertIn("频道连接成功后可开启共享", panel._share_hint.text())

        # 2. 已连接：启用共享按钮并恢复常规提示，聚焦到共享按钮
        panel.set_channels([_snap("receiving")], 0)
        QApplication.processEvents()
        self.assertTrue(panel._share_btn.isEnabled())
        self.assertIn("开启后房间内队友可直接切到你的视角", panel._share_hint.text())
        panel._share_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(panel.focusWidget(), panel._share_btn)

        # 3. 断线：禁用共享按钮前安全迁出焦点、显示离线提示与重连横幅
        panel.set_channels(
            [
                _snap(
                    "disconnected",
                    reason="5 秒未收到数据，连接停滞",
                    reconnect_at=time.monotonic() + 8.0,
                )
            ],
            0,
        )
        QApplication.processEvents()
        self.assertFalse(panel._share_btn.isEnabled())
        self.assertIn("频道连接成功后可开启共享", panel._share_hint.text())
        self.assertFalse(panel.reconnect_banner.isHidden())
        focused = panel.focusWidget()
        self.assertIsNotNone(focused)
        self.assertIsNot(focused, panel._share_btn)

        # 4. 紧凑 640px 宽度下重连横幅与离线控制坞仍保持布局不溢出
        panel.resize(640, 540)
        QApplication.processEvents()
        self.assertLessEqual(panel.reconnect_banner.width(), panel.width())
        self.assertFalse(panel._share_btn.isEnabled())

    def test_viewer_app_toggle_share_rejects_offline_before_opening_picker(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5701"}]
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        vapp.panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        vapp.overlay.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        ch = vapp.controller.active_channel
        assert ch is not None
        for offline_status in ("disconnected", "connecting"):
            ch.status = offline_status
            with patch.object(vapp, "_open_share_picker") as mock_picker:
                vapp._on_toggle_share(True)
            mock_picker.assert_not_called()
            self.assertFalse(ch.share_enabled)
            self.assertTrue(vapp.panel._status_bar_label.is_error())
            self.assertIn("尚未连接", vapp.panel._status_bar_label.text())

    def test_room_state_fallback_posts_teammate_name_notice_for_stopped_and_departed(self) -> None:
        import json

        owner = _MinimalOwner()
        notices: list[tuple[str, bool]] = []
        owner.show_panel_status = lambda msg, error=False: notices.append((msg, error))  # type: ignore[method-assign]

        ch = Channel("开黑小队 A", "127.0.0.1:5700", owner=owner, auto_start=False)

        # 场景 A：队友「小林」停止共享但仍在房间内
        ch._handle_ctrl(
            json.dumps(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "开黑小队 A",
                    "self_id": "viewer:1",
                    "members": [
                        {"id": "peer:2", "name": "小林", "sharing": True, "watching": "local"},
                        {"id": "viewer:1", "name": "我", "sharing": False, "watching": "peer:2"},
                    ],
                }
            ).encode("utf-8")
        )
        ch.watch_source = "peer:2"
        notices.clear()
        ch._handle_ctrl(
            json.dumps(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "开黑小队 A",
                    "self_id": "viewer:1",
                    "members": [
                        {"id": "peer:2", "name": "小林", "sharing": False, "watching": "local"},
                        {"id": "viewer:1", "name": "我", "sharing": False, "watching": "local"},
                    ],
                }
            ).encode("utf-8")
        )
        self.assertEqual(ch.watch_source, "local")
        self.assertEqual(len(notices), 1)
        self.assertIn("小林", notices[0][0])
        self.assertIn("已停止共享", notices[0][0])
        self.assertFalse(notices[0][1])

        # 场景 B：队友「阿杰」直接离开房间（新 ROOM_STATE 已无该成员，需从旧 room_state 捕获昵称）
        ch._handle_ctrl(
            json.dumps(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "开黑小队 A",
                    "self_id": "viewer:1",
                    "members": [
                        {"id": "peer:3", "name": "阿杰", "sharing": True, "watching": "local"},
                        {"id": "viewer:1", "name": "我", "sharing": False, "watching": "peer:3"},
                    ],
                }
            ).encode("utf-8")
        )
        ch.watch_source = "peer:3"
        notices.clear()
        ch._handle_ctrl(
            json.dumps(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "开黑小队 A",
                    "self_id": "viewer:1",
                    "members": [
                        {"id": "viewer:1", "name": "我", "sharing": False, "watching": "local"},
                    ],
                }
            ).encode("utf-8")
        )
        self.assertEqual(ch.watch_source, "local")
        self.assertEqual(len(notices), 1)
        self.assertIn("阿杰", notices[0][0])
        self.assertIn("已停止共享", notices[0][0])


class TestProbeRegistrationPolicyAndLoginDialog(unittest.TestCase):
    def _probe_server(
        self,
        *,
        allow_register: str,
        seed_user: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        srv = _TestHostServer(
            auth_enabled=True,
            allow_register=allow_register,
            seed_user=seed_user,
        )
        self.addCleanup(srv.close)

        from cooppeek.protocol.tls import wrap_client_socket

        raw = socket.create_connection(("127.0.0.1", srv.port), timeout=5.0)
        tls_sock, _fp = wrap_client_socket(raw, expected_fp="", timeout=5.0)
        self.addCleanup(tls_sock.close)
        client_handshake(tls_sock, deadline=time.monotonic() + 5.0)
        send_msg(tls_sock, {"action": Act.PROBE.value, "proto": list(PROTOCOL_VERSION)})
        return recv_msg(tls_sock, deadline=time.monotonic() + 5.0)

    def test_host_probe_serializes_registration_policy_for_all_modes(self) -> None:
        open_reply = self._probe_server(allow_register="open")
        self.assertFalse(open_reply.get("ok"))
        self.assertEqual(open_reply.get("msg"), "需要登录")
        self.assertIs(open_reply.get("allow_register"), True)
        self.assertEqual(open_reply.get("register_reason"), "")

        boot_empty = self._probe_server(allow_register="bootstrap", seed_user=None)
        self.assertIs(boot_empty.get("allow_register"), True)
        self.assertEqual(boot_empty.get("register_reason"), "")

        boot_used = self._probe_server(allow_register="bootstrap", seed_user=("Alice", "pass1234"))
        self.assertIs(boot_used.get("allow_register"), False)
        self.assertTrue(boot_used.get("register_reason"))

        closed_reply = self._probe_server(allow_register="closed")
        self.assertIs(closed_reply.get("allow_register"), False)
        self.assertTrue(closed_reply.get("register_reason"))

    def test_channel_probe_parses_closed_bootstrap_and_legacy_fallback(self) -> None:
        # 1. bootstrap 已占用 -> allow_register=False 且带非空 register_reason
        srv = _TestHostServer(
            auth_enabled=True,
            allow_register="bootstrap",
            seed_user=("Alice", "pass1234"),
        )
        self.addCleanup(srv.close)

        owner = _MinimalOwner(backoff_base=10.0)
        ch = Channel("引导房", srv.addr, owner=owner, auto_start=True, active=True)
        self.addCleanup(ch.stop)
        self.assertTrue(owner.prompt_ev.wait(timeout=4.0))
        allow_reg, reg_reason = owner.recorded_allow_register[0]
        self.assertFalse(allow_reg)
        self.assertIn("自助注册已关闭", reg_reason)

        # 2. 旧版 v3.0 服务端未返回 allow_register -> 兼容回退为 True
        legacy_srv = _LegacyProbeServer()
        self.addCleanup(legacy_srv.close)

        legacy_owner = _MinimalOwner(backoff_base=10.0)
        ch_legacy = Channel(
            "旧版房", legacy_srv.addr, owner=legacy_owner, auto_start=True, active=True
        )
        self.addCleanup(ch_legacy.stop)
        self.assertTrue(legacy_owner.prompt_ev.wait(timeout=4.0))
        legacy_allow, legacy_reason = legacy_owner.recorded_allow_register[0]
        self.assertTrue(legacy_allow)
        self.assertEqual(legacy_reason, "")

    def test_login_dialog_gates_register_tab_and_renders_plain_text_guidance(self) -> None:
        dlg = LoginDialog(
            "引导房",
            "127.0.0.1:5700",
            initial_mode="register",
            allow_register=False,
            register_reason="<b>自助注册已关闭</b>\n请联系房主添加账号",
        )
        self.addCleanup(dlg.close)

        self.assertEqual(dlg._tabs.currentIndex(), 0)
        self.assertFalse(dlg._tabs.isTabEnabled(1))
        self.assertFalse(dlg._register_note.isHidden())
        self.assertEqual(dlg._register_note.textFormat(), Qt.TextFormat.PlainText)
        self.assertNotIn("\n", dlg._register_note.text())
        self.assertIn("<b>自助注册已关闭</b>", dlg._register_note.text())

        expected_note = "<b>自助注册已关闭</b> 请联系房主添加账号"
        tip = dlg._tabs.tabToolTip(1)
        self.assertEqual(tip, plain_tooltip(expected_note))
        doc = QTextDocument()
        doc.setHtml(tip)
        self.assertIn("<b>自助注册已关闭</b>", doc.toPlainText())
        self.assertEqual(doc.toPlainText(), expected_note)

        # 即使强行切到注册页并提交，也会被拦回登录页
        dlg._tabs.setCurrentIndex(1)
        dlg._on_submit()
        self.assertIsNone(dlg.result_creds)
        self.assertEqual(dlg._tabs.currentIndex(), 0)


if __name__ == "__main__":
    unittest.main()
