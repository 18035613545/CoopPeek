# -*- coding: utf-8 -*-
"""专用 TLS 证书信任状态（tls_blocked）、引导式指纹更新与 Host Console 指纹展示回归测试。"""

from __future__ import annotations

import copy
import socket
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QPushButton

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import handle_client
from cooppeek.protocol.tls import ensure_host_certificate, format_fingerprint
from cooppeek.ui.dialogs import CertConfirmDialog
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import get_announcer
from cooppeek.viewer.channel import Channel, ChannelSnapshot


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


class _LoopbackTlsHost:
    """最小真实 TLS 1.3 环回主机（关闭账户准入，便于专注验证 TLS 固定与轮换流程）。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        cfg["host"]["auth"]["required"] = False
        cfg["host"]["room_name"] = "TLS测试房"
        cert_path, key_path, cert_fp = ensure_host_certificate(self._tmp.name)
        self.runtime = HostRuntime(cfg, cert_dir=self._tmp.name)
        self.cert_path = cert_path
        self.key_path = key_path
        self.cert_fp = cert_fp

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
        self._th.join(timeout=1.5)
        self.runtime.shutdown()
        self._tmp.cleanup()


class _CertOwner:
    def __init__(self, decisions: list[bool], *, interactive: bool = True) -> None:
        self.cfg: dict[str, Any] = {
            "viewer": {
                "reconnect": {"base_s": 0.05, "max_s": 0.2, "factor": 2.0},
            }
        }
        self.mainloop_ready = threading.Event()
        self.mainloop_ready.set()
        self.has_cert_confirm_ui = interactive
        self._decisions = list(decisions)
        self.cert_prompts: list[str] = []
        self.prompt_ev = threading.Event()
        self.status_ev = threading.Event()
        self.saved_count = 0

    def post_ui(self, fn: Any) -> None:
        fn()

    def enqueue_cert_confirm(
        self, channel: Channel, peer_fp: str, done: threading.Event, box: dict[str, Any]
    ) -> None:
        self.cert_prompts.append(peer_fp)
        self.prompt_ev.set()
        box["trusted"] = self._decisions.pop(0) if self._decisions else False
        done.set()

    def enqueue_cred_request(
        self, channel: Channel, done: threading.Event, box: dict[str, Any]
    ) -> None:
        box["result"] = None
        done.set()

    def notify_frame(self, channel: Any) -> None:
        pass

    def notify_status(self, channel: Any) -> None:
        self.status_ev.set()

    def notify_room_changed(self, channel: Any) -> None:
        pass

    def show_panel_status(self, msg: str, error: bool = False) -> None:
        pass

    def ask_share_invite(self, channel: Any, requester: str) -> None:
        pass

    def save_channels(self) -> None:
        self.saved_count += 1


def _wait_until(pred: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


class TestTlsTrustStateAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        get_announcer().reset()

    def test_tofu_rejection_enters_tls_blocked_pauses_and_recovers_on_reverify(self) -> None:
        """拒绝首次 TOFU 弹窗后进入 tls_blocked 并停止自动重连，直至用户点击重新验证。"""
        host = _LoopbackTlsHost()
        self.addCleanup(host.close)

        owner = _CertOwner([False, True], interactive=True)
        ch = Channel("手工房", host.addr, owner=owner, auto_start=True, active=True)
        self.addCleanup(ch.stop)

        self.assertTrue(owner.prompt_ev.wait(timeout=3.0))
        self.assertTrue(_wait_until(lambda: ch.status == "tls_blocked", timeout=3.0))
        snap = ch.snapshot()
        self.assertEqual(snap.status, "tls_blocked")
        self.assertEqual(snap.tls_reason, "tofu_rejected")
        self.assertEqual(snap.observed_peer_fp, host.cert_fp)
        self.assertEqual(snap.pinned_fp, "")
        self.assertFalse(snap.auth_pending)
        self.assertEqual(snap.auth_msg, "")

        # 确认不会在后台继续自动重连或重弹证书确认框（即使收到普通 wake_reconnect）
        ch.wake_reconnect()
        time.sleep(0.25)
        self.assertEqual(len(owner.cert_prompts), 1)
        self.assertEqual(ch.status, "tls_blocked")

        # 触发重新验证后应弹出第二次确认并成功建连固定指纹
        owner.prompt_ev.clear()
        ch.reverify_certificate()
        self.assertTrue(owner.prompt_ev.wait(timeout=3.0))
        self.assertTrue(_wait_until(lambda: ch.status == "receiving", timeout=4.0))
        self.assertEqual(ch.cert_fp, host.cert_fp)
        self.assertGreaterEqual(owner.saved_count, 1)

    def test_pin_mismatch_pauses_and_update_cert_pin_persists_without_clearing_auth(self) -> None:
        """证书指纹不匹配时暂停于 tls_blocked，update_cert_pin 校验落盘且保留已保存账户凭据。"""
        host = _LoopbackTlsHost()
        self.addCleanup(host.close)

        old_fp = ("0" if host.cert_fp[0] != "0" else "1") + host.cert_fp[1:]
        saved_auth = {"username": "alice", "token": "secret-token"}
        owner = _CertOwner([], interactive=True)
        ch = Channel(
            "轮换房",
            host.addr,
            auth=saved_auth,
            cert_fp=old_fp,
            owner=owner,
            auto_start=True,
            active=True,
        )
        self.addCleanup(ch.stop)

        self.assertTrue(_wait_until(lambda: ch.status == "tls_blocked", timeout=3.0))
        snap = ch.snapshot()
        self.assertEqual(snap.tls_reason, "pin_mismatch")
        self.assertEqual(snap.pinned_fp, old_fp)
        self.assertEqual(snap.observed_peer_fp, host.cert_fp)
        self.assertFalse(snap.auth_pending)
        self.assertEqual(snap.auth_msg, "")

        # 非法或空指纹必须 fail-closed
        with self.assertRaises(ValueError):
            ch.update_cert_pin("")
        with self.assertRaises(ValueError):
            ch.update_cert_pin("bad-fp")
        self.assertEqual(ch.cert_fp, old_fp)
        self.assertEqual(ch.status, "tls_blocked")

        # 更新为观测到的新指纹并持久化，保留账户凭据并恢复连接
        updated = ch.update_cert_pin(snap.observed_peer_fp, persist=True)
        self.assertEqual(updated, host.cert_fp)
        self.assertEqual(ch.cert_fp, host.cert_fp)
        self.assertEqual(owner.saved_count, 1)
        self.assertEqual(ch.auth, saved_auth)
        self.assertTrue(_wait_until(lambda: ch.status == "receiving", timeout=4.0))
        self.assertEqual(ch.snapshot().tls_reason, "")

    def test_viewer_panel_routes_tls_blocked_to_tls_banner_and_hides_auth_controls(self) -> None:
        """ViewerPanel 在 tls_blocked 下显示 TlsTrustBanner 并隐藏 AuthBanner 与切换账号按钮。"""
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        panel.show()
        QApplication.processEvents()

        reverify_calls: list[int] = []
        update_pin_calls: list[int] = []
        panel.sig_reverify_tls.connect(lambda: reverify_calls.append(1))
        panel.sig_update_tls_pin.connect(lambda: update_pin_calls.append(1))

        fp_old = "a" * 64
        fp_new = "b" * 64

        # 1) TOFU 拒绝场景：证书未信任 + 重新验证指纹
        snap_tofu = ChannelSnapshot(
            name="周末开黑小队",
            addr="192.168.1.20:5700",
            status="tls_blocked",
            auth_msg="",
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
            tls_reason="tofu_rejected",
            tls_error="未信任主机证书，已拒绝连接",
            pinned_fp="",
            observed_peer_fp=fp_new,
        )
        panel.set_channels([snap_tofu], 0)
        QApplication.processEvents()
        self.assertFalse(panel.tls_banner.isHidden())
        self.assertTrue(panel.auth_banner.isHidden())
        self.assertTrue(panel.kick_banner.isHidden())
        self.assertTrue(panel.reconnect_banner.isHidden())
        self.assertTrue(panel._switch_account_btn.isHidden())
        self.assertIn("证书未信任", panel.tls_banner.badge_text())
        self.assertEqual(panel.tls_banner.action_btn.text(), "重新验证指纹")
        panel.tls_banner.action_btn.click()
        self.assertEqual(len(reverify_calls), 1)
        self.assertEqual(len(update_pin_calls), 0)

        # 2) 指纹不匹配场景：证书已变更 + 核对并更新证书
        snap_mismatch = ChannelSnapshot(
            name="周末开黑小队",
            addr="192.168.1.20:5700",
            status="tls_blocked",
            auth_msg="",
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
            tls_reason="pin_mismatch",
            tls_error="主机证书指纹不匹配",
            pinned_fp=fp_old,
            observed_peer_fp=fp_new,
        )
        panel.set_channels([snap_mismatch], 0)
        QApplication.processEvents()
        self.assertFalse(panel.tls_banner.isHidden())
        self.assertTrue(panel.auth_banner.isHidden())
        self.assertIn("证书已变更", panel.tls_banner.badge_text())
        self.assertEqual(panel.tls_banner.action_btn.text(), "核对并更新证书")
        panel.tls_banner.action_btn.click()
        self.assertEqual(len(update_pin_calls), 1)

    def test_cert_confirm_dialog_supports_tofu_and_pin_mismatch_comparison(self) -> None:
        """CertConfirmDialog 同时支持首次 TOFU 模式与旧/新双指纹对比模式。"""
        fp_old = "3a7f129c" * 8
        fp_new = "9e41b802" * 8

        dlg_tofu = CertConfirmDialog("周末开黑小队", "192.168.1.20:5700", fp_new)
        self.addCleanup(dlg_tofu.close)
        self.assertEqual(dlg_tofu.windowTitle(), "确认主机 TLS 证书")
        self.assertEqual(dlg_tofu.trust_btn.text(), "信任并固定")
        self.assertEqual(dlg_tofu.reject_btn.text(), "拒绝连接")
        self.assertIsNone(dlg_tofu._old_fp_label)

        dlg_cmp = CertConfirmDialog(
            "周末开黑小队",
            "192.168.1.20:5700",
            fp_new,
            previous_fingerprint=fp_old,
        )
        self.addCleanup(dlg_cmp.close)
        self.assertEqual(dlg_cmp.windowTitle(), "主机 TLS 证书已变更")
        self.assertEqual(dlg_cmp.trust_btn.text(), "信任新证书并更新固定")
        self.assertEqual(dlg_cmp.reject_btn.text(), "拒绝连接")
        self.assertIsNotNone(dlg_cmp._old_fp_label)
        self.assertEqual(dlg_cmp._formatted_old_fp, format_fingerprint(fp_old))
        self.assertEqual(dlg_cmp._formatted_new_fp, format_fingerprint(fp_new))

        copy_btns = [b for b in dlg_cmp.findChildren(QPushButton) if b.text() == "复制"]
        self.assertEqual(len(copy_btns), 2)
        copy_btns[1].click()
        cb = QGuiApplication.clipboard()
        if cb is not None:
            self.assertEqual(cb.text(), format_fingerprint(fp_new))

    def test_viewer_app_on_update_tls_pin_accept_and_reject(self) -> None:
        """ViewerApp._on_update_tls_pin 打开双指纹对比框，确认后更新指纹并异步持久化。"""
        fp_old = "1" * 64
        fp_new = "2" * 64
        snap = ChannelSnapshot(
            name="轮换房",
            addr="192.168.1.20:5700",
            status="tls_blocked",
            auth_msg="",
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
            tls_reason="pin_mismatch",
            tls_error="主机证书指纹不匹配",
            pinned_fp=fp_old,
            observed_peer_fp=fp_new,
        )
        active = MagicMock()
        active.name = "轮换房"
        active.snapshot.return_value = snap
        panel = MagicMock()
        panel.isVisible.return_value = False
        app = SimpleNamespace(
            controller=SimpleNamespace(active_channel=active),
            panel=panel,
            _cert_modal_open=False,
            _cred_modal_open=False,
            _last_drawn_serial=(0, 0),
            _refresh_all_views=MagicMock(),
            _persist_channels_async=MagicMock(),
            _on_reverify_tls=MagicMock(),
        )

        with patch("cooppeek.ui.viewer_app.CertConfirmDialog") as mock_dlg_cls:
            mock_dlg_cls.DialogCode = CertConfirmDialog.DialogCode
            mock_dlg_cls.return_value.exec.return_value = CertConfirmDialog.DialogCode.Rejected
            ViewerApp._on_update_tls_pin(app)  # type: ignore[arg-type]
            active.update_cert_pin.assert_not_called()
            app._persist_channels_async.assert_not_called()

        with patch("cooppeek.ui.viewer_app.CertConfirmDialog") as mock_dlg_cls:
            mock_dlg_cls.DialogCode = CertConfirmDialog.DialogCode
            mock_dlg_cls.return_value.exec.return_value = CertConfirmDialog.DialogCode.Accepted
            ViewerApp._on_update_tls_pin(app)  # type: ignore[arg-type]
            mock_dlg_cls.assert_called_once_with(
                "轮换房",
                "192.168.1.20:5700",
                fp_new,
                previous_fingerprint=fp_old,
                parent=None,
            )
            active.update_cert_pin.assert_called_once_with(fp_new, persist=False)
            app._persist_channels_async.assert_called_once()
            app._refresh_all_views.assert_called_once()

    def test_host_console_displays_and_copies_live_cert_fingerprint(self) -> None:
        """HostConsoleWindow 概览与准入页均展示实时格式化 SHA-256 指纹并支持一键复制。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        rt = HostRuntime(cfg, cert_dir=tmp.name)
        self.addCleanup(rt.shutdown)

        win = HostConsoleWindow(
            runtime=rt,
            monitors=["0: 全部屏幕 (1920x1080)"],
            enable_tray=False,
        )
        self.addCleanup(win.close)
        win._poll_timer.stop()

        expected = format_fingerprint(rt.get_cert_fingerprint())
        self.assertTrue(expected)
        self.assertEqual(win._overview_fp_in.text(), expected)
        self.assertEqual(win._auth_fp_in.text(), expected)
        self.assertTrue(win._overview_fp_in.isReadOnly())
        self.assertTrue(win._auth_fp_in.isReadOnly())
        self.assertTrue(win._overview_copy_fp_btn.isEnabled())
        self.assertTrue(win._auth_copy_fp_btn.isEnabled())

        win._overview_copy_fp_btn.click()
        cb = QGuiApplication.clipboard()
        if cb is not None:
            self.assertEqual(cb.text(), expected)

        # 验证从 get_snapshot()["cert_fingerprint"] 轮询也能同步更新
        rotated = "f" * 64
        with patch.object(
            rt,
            "get_snapshot",
            return_value={
                "cert_fingerprint": rotated,
                "perf": {},
                "net_status": {},
                "clients": [],
                "frp_running": False,
                "local_paused": False,
            },
        ):
            win._on_poll()
        self.assertEqual(win._overview_fp_in.text(), format_fingerprint(rotated))
        self.assertEqual(win._auth_fp_in.text(), format_fingerprint(rotated))
        win._auth_copy_fp_btn.click()
        if cb is not None:
            self.assertEqual(cb.text(), format_fingerprint(rotated))
