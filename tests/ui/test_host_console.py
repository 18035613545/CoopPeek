# -*- coding: utf-8 -*-
"""HostConsoleWindow 局域网监听控件、邀请码防呆与 FRP 一键导入回归测试。"""

from __future__ import annotations

import copy
import socket
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import bind_listener
from cooppeek.protocol.invite import parse_invite
from cooppeek.ui.host_console import HostConsoleWindow, run_host_gui


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


def _pump_until(pred: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.005)
    QApplication.processEvents()
    return bool(pred())


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class TestHostConsoleLanAndFrp(unittest.TestCase):
    def _make_console(
        self,
        *,
        listen_host: str = "127.0.0.1",
        connection_mode: str | None = None,
        port: int | None = None,
        public_addr: str = "",
        room_name: str = "",
        lan_ip: str | None = "192.168.1.25",
    ) -> tuple[HostRuntime, HostConsoleWindow]:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = listen_host
        if connection_mode is not None:
            cfg["host"]["connection_mode"] = connection_mode
        elif listen_host in ("0.0.0.0", "::"):
            cfg["host"]["connection_mode"] = "lan"
        cfg["host"]["port"] = _free_port() if port is None else port
        cfg["host"]["room_name"] = room_name
        cfg["host"]["frp"]["public_addr"] = public_addr
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        self.assertIsNotNone(bind_listener(rt))

        with patch("cooppeek.ui.host_console.detect_lan_ipv4", return_value=lan_ip):
            win = HostConsoleWindow(runtime=rt, monitors=["0: 全部屏幕 (1920x1080)"])
            self.assertTrue(_pump_until(lambda: not win._lan_probe_in_flight))
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(win.close)
        return rt, win

    @staticmethod
    def _select_mode(win: HostConsoleWindow, mode: str, *, apply: bool = True) -> None:
        idx = win._conn_mode_combo.findData(mode)
        assert idx >= 0, f"missing mode {mode}"
        win._conn_mode_combo.setCurrentIndex(idx)
        if apply:
            win._apply_listen_btn.click()

    def test_overview_connection_mode_rebind_lan_ip_dropdown_and_topbar_badges(self) -> None:
        rt, win = self._make_console(lan_ip="192.168.1.42")
        self.assertEqual(win._current_connection_mode(), "local")
        self.assertTrue(win._lan_helper_frame.isHidden())
        self.assertTrue(win._frp_helper_frame.isHidden())

        # 默认本机测试模式下，顶栏应显示中性本地状态而非绿色就绪
        win._on_poll()
        self.assertEqual(win._srv_dot._state, "local")
        self.assertIn("仅本机", win._srv_lbl.text())

        # 切换到局域网模式：热重绑 0.0.0.0:<port>、持久化 connection_mode、显示 LAN 候选与防火墙提示
        new_port = _free_port()
        with (
            patch("cooppeek.host.server.save_config", return_value=True),
            patch(
                "cooppeek.ui.host_console.detect_lan_ipv4_list",
                return_value=["192.168.1.42", "10.0.0.9"],
            ),
        ):
            win._port_spin.setValue(new_port)
            self._select_mode(win, "lan")
            self.assertTrue(
                _pump_until(lambda: not win._rebind_in_flight and not win._lan_probe_in_flight)
            )
        self.assertEqual(rt.cfg["host"]["listen_host"], "0.0.0.0")
        self.assertEqual(rt.cfg["host"]["connection_mode"], "lan")
        self.assertEqual(rt.cfg["host"]["port"], new_port)
        self.assertEqual(rt.bound_addr, "0.0.0.0")
        self.assertEqual(win._srv_dot._state, "ok")
        self.assertIn("0.0.0.0:%d" % new_port, win._srv_lbl.text())
        self.assertFalse(win._lan_helper_frame.isHidden())
        self.assertFalse(win._lan_fw_hint.isHidden())
        self.assertEqual(win._lan_ip_combo.count(), 2)
        self.assertEqual(win._lan_ip_combo.currentText(), "192.168.1.42:%d" % new_port)

        # 一键填入局域网地址应使用 <lan_ip>:<port>
        win._on_fill_lan_addr()
        self.assertEqual(win._public_addr_in.text(), "192.168.1.42:%d" % new_port)

        # 切换回 SakuraFrp 模式：热重绑回 127.0.0.1:<port> 并更新 config；未启动隧道时显示引导与非绿色状态
        with patch("cooppeek.host.server.save_config", return_value=True):
            self._select_mode(win, "frp")
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertEqual(rt.cfg["host"]["listen_host"], "127.0.0.1")
        self.assertEqual(rt.cfg["host"]["connection_mode"], "frp")
        self.assertEqual(rt.bound_addr, "127.0.0.1")
        self.assertEqual(win._srv_dot._state, "warn")
        self.assertFalse(win._frp_helper_frame.isHidden())

        # 若隧道运行中，顶栏切换为绿色隧道就绪状态
        with patch.object(rt.frp, "is_running", return_value=True):
            win._on_poll()
        self.assertEqual(win._srv_dot._state, "ok")
        self.assertIn("隧道就绪", win._srv_lbl.text())

    def test_copy_invite_guardrails_across_modes_and_live_mismatch_detection(self) -> None:
        rt, win = self._make_console(listen_host="127.0.0.1", public_addr="")
        cb = QGuiApplication.clipboard()
        assert cb is not None
        cb.setText("SENTINEL")

        # 1) 首次启动默认本机测试且空地址：保存脏房间名，不静默复制 127.0.0.1，提供显式本机复制入口
        win._room_name_in.setText("周末开黑房")
        with patch("cooppeek.ui.host_console.save_config", return_value=True) as mock_save:
            win._on_copy_invite()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        mock_save.assert_called_once()
        self.assertEqual(rt.cfg["host"]["room_name"], "周末开黑房")
        self.assertEqual(cb.text(), "SENTINEL")
        self.assertFalse(win._invite_warn_frame.isHidden())
        self.assertFalse(win._warn_copy_local_btn.isHidden())
        self.assertTrue(win._status_lbl.is_error())

        # 2) 本机测试模式下显式填入回环地址：允许复制但必须给出清晰的仅本机警告
        win._public_addr_in.setText("127.0.0.1:5700")
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_copy_invite()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        local_info = parse_invite(cb.text())
        self.assertEqual(local_info.addr, "127.0.0.1:5700")
        self.assertIn("仅限本机", win._status_lbl.text())

        # 3) 局域网与 SakuraFrp 模式下：严格阻止复制回环地址（127.0.0.1 / localhost / [::1]）
        for mode in ("lan", "frp"):
            with patch("cooppeek.host.server.save_config", return_value=True):
                self._select_mode(win, mode)
                self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
            for bad_addr in ("127.0.0.1:5700", "localhost:5700", "[::1]:5700"):
                with self.subTest(mode=mode, bad_addr=bad_addr):
                    cb.setText("SENTINEL")
                    win._public_addr_in.setText(bad_addr)
                    with patch("cooppeek.ui.host_console.save_config", return_value=True):
                        win._on_copy_invite()
                        self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
                    self.assertEqual(cb.text(), "SENTINEL")
                    self.assertFalse(win._invite_warn_frame.isHidden())
                    self.assertTrue(win._status_lbl.is_error())

        # 4) 实时绑定冲突检测：在 127.0.0.1 且 FRP 未启动时输入局域网 IP，立即显示冲突提示并可一键切到局域网模式
        win._public_addr_in.setText("192.168.1.25:5700")
        self.assertFalse(win._invite_warn_frame.isHidden())
        self.assertFalse(win._warn_enable_lan_btn.isHidden())
        self.assertIn("不匹配", win._invite_warn_lbl.text())

        with (
            patch("cooppeek.host.server.save_config", return_value=True),
            patch("cooppeek.ui.host_console.save_config", return_value=True),
        ):
            win._on_quick_enable_lan()
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertEqual(win._current_connection_mode(), "lan")
        self.assertEqual(rt.bound_addr, "0.0.0.0")
        self.assertTrue(win._invite_warn_frame.isHidden())

        # 5) 局域网模式下复制局域网地址：无告警且正常复制
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_copy_invite()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertTrue(win._invite_warn_frame.isHidden())
        self.assertFalse(win._status_lbl.is_error())
        info = parse_invite(cb.text())
        self.assertEqual(info.addr, "192.168.1.25:5700")
        self.assertEqual(info.room_name, "周末开黑房")

    def test_frp_paste_import_port_mismatch_align_and_file_picker(self) -> None:
        start_port = _free_port()
        aligned_port = _free_port()
        rt, win = self._make_console(port=start_port)

        secret_token = "sakura-super-secret-token-999"
        snippet = f"""
            serverAddr = "frp.example.test"
            [auth]
            token = "{secret_token}"
            [[proxies]]
            name = "123456"
            localPort = {aligned_port}
            remotePort = 25001
        """
        win._frp_paste_in.setPlainText(snippet)
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_import_frpc_config()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))

        # token、tunnel_ids、Overview 的 public_addr 全部自动填充，且明文粘贴框已清空
        self.assertEqual(win._frp_token_in.text(), secret_token)
        self.assertEqual(win._frp_tunnels_in.text(), "123456")
        self.assertEqual(win._public_addr_in.text(), "frp.example.test:25001")
        self.assertEqual(win._frp_paste_in.toPlainText(), "")

        # 状态栏与告警横幅均不得泄露明文 token
        self.assertNotIn(secret_token, win._status_lbl.text())
        self.assertNotIn(secret_token, win._frp_port_warn_lbl.text())

        # local_port 与当前 host.port 不一致：显示对齐提示并支持一键对齐重绑
        self.assertFalse(win._frp_port_warn_frame.isHidden())
        self.assertEqual(win._pending_frp_local_port, aligned_port)
        with patch("cooppeek.host.server.save_config", return_value=True):
            win._on_align_frp_port()
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertEqual(rt.cfg["host"]["port"], aligned_port)
        self.assertEqual(win._port_spin.value(), aligned_port)
        self.assertTrue(win._frp_port_warn_frame.isHidden())
        self.assertIsNone(win._pending_frp_local_port)

        # 文件选择器按钮：打开 QFileDialog 并回填 _frp_path_in
        with patch(
            "cooppeek.ui.host_console.QFileDialog.getOpenFileName",
            return_value=("C:/SakuraFrp/frpc.exe", "可执行文件 (*.exe)"),
        ) as mock_dlg:
            win._on_browse_frpc()
        mock_dlg.assert_called_once()
        self.assertEqual(win._frp_path_in.text(), "C:/SakuraFrp/frpc.exe")

    def test_frp_paste_editor_tab_changes_focus_without_inserting_tab(self) -> None:
        _, win = self._make_console()
        self.assertTrue(win._frp_paste_in.tabChangesFocus())
        self.assertTrue(win._log_view.tabChangesFocus())

        # 切换到「内网穿透」页并离屏显示以激活焦点链（WCAG 2.2 SC 2.1.2 / G21）
        win._select_page(3)
        win.show()
        QApplication.processEvents()

        win._frp_paste_in.setPlainText("serverAddr = 'frp.example.test'")
        win._frp_paste_in.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._frp_paste_in)

        # 按 Tab 应将焦点前移到导入按钮，且不插入制表符
        QTest.keyClick(win._frp_paste_in, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._frp_import_btn)
        self.assertNotIn("\t", win._frp_paste_in.toPlainText())

        # 按 Shift+Tab 应将焦点后移离开粘贴编辑器，且不插入制表符
        win._frp_paste_in.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._frp_paste_in)
        QTest.keyClick(
            win._frp_paste_in,
            Qt.Key.Key_Tab,
            Qt.KeyboardModifier.ShiftModifier,
        )
        QApplication.processEvents()
        self.assertIsNotNone(win.focusWidget())
        self.assertIsNot(win.focusWidget(), win._frp_paste_in)
        self.assertIsNot(win.focusWidget(), win._frp_import_btn)
        self.assertNotIn("\t", win._frp_paste_in.toPlainText())

    def test_frp_token_loads_decrypted_and_saves_with_dpapi(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["port"] = _free_port()
        cfg["host"]["frp"]["token"] = ""
        cfg["host"]["frp"]["token_enc"] = "INITIAL_ENC_BLOB"
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        self.assertIsNotNone(bind_listener(rt))

        with (
            patch("cooppeek.ui.host_console.detect_lan_ipv4", return_value="192.168.1.25"),
            patch("cooppeek.core.config.dpapi_decrypt", return_value="decrypted-token-1"),
        ):
            win = HostConsoleWindow(runtime=rt, monitors=["0: 全部屏幕 (1920x1080)"])
            self.assertTrue(_pump_until(lambda: not win._lan_probe_in_flight))
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(win.close)

        self.assertEqual(win._frp_token_in.text(), "decrypted-token-1")

        win._frp_token_in.setText("new-secret-token-2")
        with (
            patch("cooppeek.core.config.dpapi_encrypt", return_value="NEW_ENC_BLOB"),
            patch("cooppeek.ui.host_console.save_config", return_value=True) as mock_save,
        ):
            win._on_save_frp()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        mock_save.assert_called_once()
        self.assertEqual(rt.cfg["host"]["frp"]["token"], "")
        self.assertEqual(rt.cfg["host"]["frp"]["token_enc"], "NEW_ENC_BLOB")

        # 清空输入框保存时应同时清空 token 与 token_enc
        win._frp_token_in.setText("")
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_save_frp()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertEqual(rt.cfg["host"]["frp"]["token"], "")
        self.assertEqual(rt.cfg["host"]["frp"]["token_enc"], "")

    def test_diag_export_disables_button_deduplicates_clicks_and_updates_status(self) -> None:
        _, win = self._make_console()
        started = threading.Event()
        release = threading.Event()
        worker_threads: list[int] = []

        def _fake_zip(dest: str, **_kwargs: object) -> Path:
            worker_threads.append(threading.get_ident())
            started.set()
            release.wait(timeout=2.0)
            return Path(dest) / "cooppeek-diag-test.zip"

        with tempfile.TemporaryDirectory() as td:
            with (
                patch(
                    "cooppeek.ui.host_console.QFileDialog.getExistingDirectory",
                    return_value=td,
                ) as mock_dlg,
                patch("cooppeek.ui.host_console.build_report_zip", side_effect=_fake_zip) as mock_z,
            ):
                win._on_export_diag()
                self.assertTrue(started.wait(timeout=2.0))
                self.assertTrue(win._diag_export_in_flight)
                self.assertFalse(win._diag_btn.isEnabled())
                self.assertIn("正在导出", win._status_lbl.text())

                # 导出进行中再次触发应被忽略，不重复弹窗或提交任务
                win._on_export_diag()
                mock_dlg.assert_called_once()
                mock_z.assert_called_once()

                release.set()
                self.assertTrue(_pump_until(lambda: not win._diag_export_in_flight))

        self.assertTrue(win._diag_btn.isEnabled())
        self.assertIn("cooppeek-diag-test.zip", win._status_lbl.text())
        self.assertFalse(win._status_lbl.is_error())
        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], threading.get_ident())

    def test_diag_export_failure_copies_redacted_fallback_to_clipboard(self) -> None:
        rt, win = self._make_console()
        rt.cfg["host"]["frp"]["token"] = "SUPER_SECRET_UI_TOKEN_888"
        cb = QGuiApplication.clipboard()
        assert cb is not None
        cb.setText("BEFORE")

        with tempfile.TemporaryDirectory() as td:
            with (
                patch(
                    "cooppeek.ui.host_console.QFileDialog.getExistingDirectory",
                    return_value=td,
                ),
                patch(
                    "cooppeek.ui.host_console.build_report_zip",
                    side_effect=OSError("disk full"),
                ),
            ):
                win._on_export_diag()
                self.assertTrue(_pump_until(lambda: not win._diag_export_in_flight))

        self.assertTrue(win._diag_btn.isEnabled())
        self.assertTrue(win._status_lbl.is_error())
        self.assertIn("disk full", win._status_lbl.text())
        self.assertNotEqual(cb.text(), "BEFORE")
        self.assertNotIn("SUPER_SECRET_UI_TOKEN_888", cb.text())
        self.assertIn("在线客户端数: 0", cb.text())

    def test_diag_export_closing_window_mid_export_is_safe(self) -> None:
        _, win = self._make_console()
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def _slow_zip(dest: str, **_kwargs: object) -> Path:
            started.set()
            release.wait(timeout=2.0)
            finished.set()
            return Path(dest) / "late.zip"

        with tempfile.TemporaryDirectory() as td:
            with (
                patch(
                    "cooppeek.ui.host_console.QFileDialog.getExistingDirectory",
                    return_value=td,
                ),
                patch("cooppeek.ui.host_console.build_report_zip", side_effect=_slow_zip),
            ):
                win._on_export_diag()
                self.assertTrue(started.wait(timeout=2.0))
                win.close()
                release.set()
                self.assertTrue(finished.wait(timeout=2.0))
                QApplication.processEvents()
        self.assertTrue(win._shutting_down)

    def test_encoder_dropdown_canonical_keys_legacy_load_and_live_resolution(self) -> None:
        from PySide6.QtWidgets import QLabel

        from cooppeek.media.codec import _ENCODER_CHAIN, CANONICAL_ENCODERS
        from cooppeek.ui.share_picker import SHARE_RESOLUTION_PRESETS

        rt, win = self._make_console()
        # 1. 下拉选项必须全部映射到规范键（含 qsv / amf，非 jpeg 键均在 _ENCODER_CHAIN 中）
        keys = [win._enc_combo.itemData(i) for i in range(win._enc_combo.count())]
        self.assertEqual(tuple(keys), CANONICAL_ENCODERS)
        for key in keys:
            if key != "jpeg":
                self.assertIn(key, _ENCODER_CHAIN)

        # 2. 画质卡片已支持热切换，不再显示重启提示横幅或“需重启共享端”文案
        self.assertFalse(hasattr(win, "_enc_restart_banner"))
        video_page = win._stack.widget(1)
        labels_text = " ".join(lbl.text() for lbl in video_page.findChildren(QLabel))
        self.assertNotIn("需重启共享端", labels_text)
        self.assertIn("实时生效", labels_text)

        # 3. 加载旧版原始 FFmpeg 名称时自动映射为规范键
        for legacy, expected in (
            ("h264_nvenc", "nvenc"),
            ("hevc_nvenc", "hevc"),
            ("h264_qsv", "qsv"),
            ("hevc_qsv", "qsv"),
            ("h264_amf", "amf"),
            ("hevc_amf", "amf"),
            ("libx264", "x264"),
            ("jpeg", "jpeg"),
        ):
            rt.cfg["host"]["codec"]["encoder"] = legacy
            win._load_config_into_forms()
            self.assertEqual(win._enc_combo.currentData(), expected)

        # 4. 分辨率预设加载、保存并热同步到 runtime.slot
        preset_widths = [win._res_combo.itemData(i) for i in range(win._res_combo.count())]
        self.assertEqual(preset_widths, [w for _lbl, w in SHARE_RESOLUTION_PRESETS])
        self.assertEqual(win._res_combo.currentData(), 1280)

        idx_1080 = win._res_combo.findData(1920)
        self.assertGreaterEqual(idx_1080, 0)
        win._res_combo.setCurrentIndex(idx_1080)
        qsv_idx = win._enc_combo.findData("qsv")
        self.assertGreaterEqual(qsv_idx, 0)
        win._enc_combo.setCurrentIndex(qsv_idx)

        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_save_video()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertEqual(rt.cfg["host"]["codec"]["target_width"], 1920)
        self.assertEqual(rt.cfg["host"]["codec"]["encoder"], "qsv")
        self.assertEqual(rt.slot["target_width"], 1920)
        self.assertEqual(rt.slot["encoder_sel"], "qsv")

        # 5. 自定义 target_width 不在预设列表中时应被保留而不被覆盖
        rt.cfg["host"]["codec"]["target_width"] = 1600
        win._load_config_into_forms()
        self.assertEqual(win._res_combo.currentData(), 1600)
        self.assertIn("1600", win._res_combo.currentText())
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_save_video()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertEqual(rt.cfg["host"]["codec"]["target_width"], 1600)
        self.assertEqual(rt.slot["target_width"], 1600)

    def test_save_video_applies_live_bitrate_asynchronously(self) -> None:
        applied = threading.Event()
        calls: list[int] = []

        class _DummyEnc:
            available = True

            def set_bitrate(self, bps: int) -> bool:
                calls.append(bps)
                applied.set()
                return True

        rt, win = self._make_console()
        with rt.codec_lock:
            rt.video_encoder = _DummyEnc()  # type: ignore[assignment]

        win._br_spin.setValue(3600)
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_save_video()
            self.assertTrue(applied.wait(timeout=1.0))
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))

        self.assertEqual(rt.target_bitrate, 3_600_000)
        self.assertEqual(rt.max_bitrate, 3_600_000)
        self.assertEqual(calls, [3_600_000])

    def test_poll_reads_dropped_frames_and_quality_feedback_badges(self) -> None:
        from cooppeek.protocol.messages import QualityFeedback

        rt, win = self._make_console()
        fake_snap = rt.get_snapshot()
        fake_snap["clients"] = [
            {
                "username": "小明",
                "addr": "10.0.0.1:5001",
                "uptime_s": 65.0,
                "rate_kbps": 800.0,
                "total_mb": 12.5,
                "dropped_frames": 0,
                "fb": QualityFeedback(rtt_ms=22.0, backlog_ms=12.0, drop_pct=0.0, fps=30.0),
            },
            {
                "username": "小红",
                "addr": "10.0.0.2:5002",
                "uptime_s": 120.0,
                "rate_kbps": 420.0,
                "total_mb": 40.0,
                "dropped_frames": 4,
                "fb": QualityFeedback(rtt_ms=180.0, backlog_ms=80.0, drop_pct=0.5, fps=28.0),
            },
            {
                "username": "阿杰",
                "addr": "10.0.0.3:5003",
                "uptime_s": 30.0,
                "rate_kbps": 150.0,
                "total_mb": 3.0,
                "dropped_frames": 0,
                "fb": QualityFeedback(rtt_ms=240.0, backlog_ms=950.0, drop_pct=15.0, fps=10.0),
            },
        ]
        with patch.object(rt, "get_snapshot", return_value=fake_snap):
            win._on_poll()

        self.assertEqual(len(win._client_rows), 3)
        row_ok, row_warn, row_err = win._client_rows[:3]
        self.assertEqual(row_ok._badge.text(), "正常")
        self.assertEqual(row_ok._badge._tone, "online")

        from PySide6.QtGui import QTextDocument

        def _tip_text(html_tip: str) -> str:
            doc = QTextDocument()
            doc.setHtml(html_tip)
            return doc.toPlainText()

        self.assertEqual(row_warn._badge.text(), "丢帧 4")
        self.assertEqual(row_warn._badge._tone, "busy")
        self.assertIn("服务端丢帧：4", _tip_text(row_warn.toolTip()))
        self.assertIn("180 ms", _tip_text(row_warn.toolTip()))

        self.assertIn("卡顿", row_err._badge.text())
        self.assertEqual(row_err._badge._tone, "error")
        self.assertIn("950 ms", _tip_text(row_err.toolTip()))
        self.assertIn("15.0%", _tip_text(row_err.toolTip()))

    def test_probe_tunnel_rejections_and_net_pill_status_mapping_and_tooltip(self) -> None:
        from PySide6.QtGui import QAccessible, QAccessibleEvent

        rt, win = self._make_console()

        # 1. frpc 未运行时点击自检，状态栏必须报错误而非声称已发起
        with (
            patch.object(rt.frp, "is_running", return_value=False),
            patch("cooppeek.ui.host_console.save_config", return_value=True),
        ):
            win._on_probe_tunnel()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertTrue(win._status_lbl.is_error())
        self.assertIn("frpc", win._status_lbl.text())

        # 2. frpc 运行但公网地址为空时，状态栏同样报错误
        win._public_addr_in.setText("")
        with (
            patch.object(rt.frp, "is_running", return_value=True),
            patch("cooppeek.ui.host_console.save_config", return_value=True),
        ):
            win._on_probe_tunnel()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertTrue(win._status_lbl.is_error())
        self.assertIn("公网地址为空", win._status_lbl.text())

        from cooppeek.ui.widgets import plain_tooltip

        # 3. _on_poll 映射 unknown -> neutral，fail -> error（含 assertive 播报 + 完整未截断 tooltip）
        rt.set_net_status("unknown", "未运行自检")
        win._on_poll()
        self.assertEqual(win._net_pill._tone, "neutral")
        self.assertEqual(win._net_pill.toolTip(), plain_tooltip("未运行自检"))

        full_detail = "无法连接 frp.example.com:20001（隧道未就绪或本地端口未指向 5700）"
        recorded: list[tuple[object, QAccessible.Event]] = []

        def _fake_update(ev: QAccessibleEvent) -> None:
            recorded.append((ev.object(), ev.type()))

        rt.set_net_status("fail", full_detail)
        with patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update):
            win._on_poll()

        self.assertEqual(win._net_pill._tone, "error")
        self.assertEqual(win._net_pill.toolTip(), plain_tooltip(full_detail))
        self.assertLessEqual(len(win._net_pill._raw_text), 22)
        self.assertIn((win._net_pill, QAccessible.Event.Alert), recorded)

    def test_frp_clipboard_paste_console_link_and_public_addr_sync(self) -> None:
        from cooppeek.core.update import PANEL_URL

        port = _free_port()
        rt, win = self._make_console(port=port)
        cb = QGuiApplication.clipboard()
        assert cb is not None

        # 1. 一键粘贴合法剪贴板配置：同步填充 token、tunnel_ids 以及 FRP/概览双页 public_addr
        secret_tok = "clip-secret-token-7788"
        cb.setText(
            f"[common]\n"
            f"server_addr = frp.clip.test\n"
            f"token = {secret_tok}\n"
            f"[tcp_demo]\n"
            f"name = 654321\n"
            f"local_port = {port}\n"
            f"remote_port = 31001\n"
        )
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._frp_paste_clip_btn.click()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))

        self.assertEqual(win._frp_token_in.text(), secret_tok)
        self.assertEqual(win._frp_tunnels_in.text(), "654321")
        self.assertEqual(win._frp_public_addr_in.text(), "frp.clip.test:31001")
        self.assertEqual(win._public_addr_in.text(), "frp.clip.test:31001")
        self.assertEqual(rt.cfg["host"]["frp"]["public_addr"], "frp.clip.test:31001")
        self.assertFalse(win._status_lbl.is_error())
        self.assertNotIn(secret_tok, win._status_lbl.text())

        # 2. 在 FRP 页手动修改 public_addr，概览页实时同步；反之亦然
        win._frp_public_addr_in.setText("frp.sync.test:32002")
        self.assertEqual(win._public_addr_in.text(), "frp.sync.test:32002")
        win._public_addr_in.setText("frp.overview.test:33003")
        self.assertEqual(win._frp_public_addr_in.text(), "frp.overview.test:33003")

        # 3. 粘贴无效剪贴板内容：显示清晰错误且不回显剪贴板敏感原文
        bad_secret = "not-a-valid-config-SECRET_BLOB_XYZ"
        cb.setText(bad_secret)
        win._frp_paste_clip_btn.click()
        self.assertTrue(win._status_lbl.is_error())
        self.assertIn("未找到可用隧道信息", win._status_lbl.text())
        self.assertNotIn(bad_secret, win._status_lbl.text())

        # 4. 点击控制台链接按钮应调用 open_url(PANEL_URL)
        with patch("cooppeek.ui.host_console.open_url", return_value=True) as mock_open:
            win._frp_panel_btn.click()
        mock_open.assert_called_once_with(PANEL_URL)
        self.assertFalse(win._status_lbl.is_error())

    def test_log_drawer_starts_collapsed_toggles_by_keyboard_and_buffers_logs(self) -> None:
        _, win = self._make_console()
        win.show()
        QApplication.processEvents()

        # 默认折叠，且折叠期间仍正常缓冲日志行
        self.assertTrue(win._log_view.isHidden())
        self.assertFalse(win._log_toggle_btn.isChecked())
        self.assertIs(win._log_title_lbl.buddy(), win._log_view)
        self.assertTrue(bool(win._log_view.accessibleName()))
        self.assertFalse(win._copy_log_btn.isHidden())

        win.append_log("12:00:01 INFO  折叠期间写入的日志")
        self.assertIn("折叠期间写入的日志", win._log_view.toPlainText())

        # 键盘 Space 展开抽屉
        win._log_toggle_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        QTest.keyClick(win._log_toggle_btn, Qt.Key.Key_Space)
        QApplication.processEvents()
        self.assertFalse(win._log_view.isHidden())
        self.assertTrue(win._log_toggle_btn.isChecked())
        self.assertIn("收起", win._log_toggle_btn.text())
        self.assertIn("折叠期间写入的日志", win._log_view.toPlainText())

        # 鼠标点击再次收起
        win._log_toggle_btn.click()
        QApplication.processEvents()
        self.assertTrue(win._log_view.isHidden())
        self.assertFalse(win._log_toggle_btn.isChecked())
        self.assertIn("展开", win._log_toggle_btn.text())

    def test_progressive_disclosure_plain_labels_and_backward_compatible_config(self) -> None:
        from PySide6.QtWidgets import QLabel

        rt, win = self._make_console()

        # 1. 高级选项区在窗口打开时全部默认折叠
        self.assertFalse(win._video_adv_section.is_expanded())
        self.assertTrue(win._video_adv_section.content.isHidden())
        self.assertFalse(win._capture_adv_section.is_expanded())
        self.assertTrue(win._capture_adv_section.content.isHidden())
        self.assertFalse(win._auth_adv_section.is_expanded())
        self.assertTrue(win._auth_adv_section.content.isHidden())

        # 2. 画质、采集、准入页面文案不含底层工程术语
        video_text = " ".join(lbl.text() for lbl in win._stack.widget(1).findChildren(QLabel))
        video_text += " " + win._abr_chk.text()
        for idx in range(win._enc_combo.count()):
            video_text += " " + win._enc_combo.itemText(idx)
        for jargon in ("ABR", "h264_nvenc", "libx264", "hevc_nvenc"):
            self.assertNotIn(jargon, video_text)

        capture_text = " ".join(lbl.text() for lbl in win._stack.widget(2).findChildren(QLabel))
        for idx in range(win._backend_combo.count()):
            capture_text += " " + win._backend_combo.itemText(idx)
        for jargon in ("dxgi", "mss"):
            self.assertNotIn(jargon, capture_text.lower())

        auth_text = " ".join(lbl.text() for lbl in win._stack.widget(4).findChildren(QLabel))
        for idx in range(win._reg_policy_combo.count()):
            auth_text += " " + win._reg_policy_combo.itemText(idx)
        for jargon in ("PBKDF2", "HMAC-SHA256", "closed", "bootstrap", "open"):
            self.assertNotIn(jargon, auth_text)

        # 3. 友好标签通过 itemData 映射到原有配置值并保持完全向后兼容
        backend_keys = [win._backend_combo.itemData(i) for i in range(win._backend_combo.count())]
        self.assertEqual(backend_keys, ["dxgi", "mss"])
        policy_keys = [
            win._reg_policy_combo.itemData(i) for i in range(win._reg_policy_combo.count())
        ]
        self.assertEqual(policy_keys, ["closed", "bootstrap", "open"])

        # 保存画质、采集、准入设置后落盘配置键完全一致
        win._fps_spin.setValue(60)
        win._scale_spin.setValue(0.85)
        win._br_spin.setValue(4200)
        win._abr_chk.setChecked(False)
        win._enc_combo.setCurrentIndex(win._enc_combo.findData("hevc"))
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_save_video()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertEqual(rt.cfg["host"]["fps"], 60)
        self.assertEqual(rt.cfg["host"]["scale"], 0.85)
        self.assertEqual(rt.cfg["host"]["codec"]["encoder"], "hevc")
        self.assertEqual(rt.cfg["host"]["codec"]["bitrate_kbps"], 4200)
        self.assertFalse(rt.cfg["host"]["perf"]["adaptive"])

        win._backend_combo.setCurrentIndex(win._backend_combo.findData("mss"))
        with (
            patch.object(rt, "update_capture") as mock_cap,
            patch("cooppeek.ui.host_console.save_config", return_value=True),
        ):
            win._on_apply_capture()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertEqual(mock_cap.call_args.kwargs["backend"], "mss")

        win._auth_en_chk.setChecked(True)
        win._reg_policy_combo.setCurrentIndex(win._reg_policy_combo.findData("bootstrap"))
        with patch("cooppeek.ui.host_console.save_config", return_value=True):
            win._on_save_auth()
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))
        self.assertTrue(rt.cfg["host"]["auth"]["enabled"])
        self.assertEqual(rt.cfg["host"]["auth"]["allow_register"], "bootstrap")

    def test_sidebar_nav_buttons_expose_native_checkable_and_checked_state(self) -> None:
        from PySide6.QtGui import QAccessible

        _, win = self._make_console()
        win.show()
        QApplication.processEvents()

        self.assertEqual(len(win._nav_buttons), 5)

        def _assert_active(expected_idx: int) -> None:
            self.assertEqual(win._stack.currentIndex(), expected_idx)
            for idx, btn in enumerate(win._nav_buttons):
                expected = idx == expected_idx
                self.assertTrue(btn.isCheckable())
                self.assertEqual(btn.isChecked(), expected)
                iface = QAccessible.queryAccessibleInterface(btn)
                self.assertIsNotNone(iface)
                assert iface is not None
                state = iface.state()
                self.assertTrue(bool(state.checkable))
                self.assertEqual(bool(state.checked), expected)

        # 初始默认选中第 0 页「概览与房间」
        _assert_active(0)

        # 通过 _select_page 切换各页，原生 checked 与无障碍状态同步更新
        for page_idx in (1, 2, 3, 4, 0):
            win._select_page(page_idx)
            QApplication.processEvents()
            _assert_active(page_idx)

        # 通过点击导航按钮切换与重复点击当前页按钮，均保持互斥且不被反选
        win._nav_buttons[3].click()
        QApplication.processEvents()
        _assert_active(3)

        self.assertEqual(win._nav_buttons[3].isChecked(), True)
        win._nav_buttons[3].click()
        QApplication.processEvents()
        _assert_active(3)

    def test_host_console_kick_row_and_kick_all_non_blocking_with_confirmation(self) -> None:
        import socket as _socket

        from PySide6.QtWidgets import QMessageBox

        from cooppeek.host.client import ClientInfo

        rt, win = self._make_console()
        s1, c1 = _socket.socketpair()
        s2, c2 = _socket.socketpair()
        for sk in (s1, c1, s2, c2):
            self.addCleanup(sk.close)
        i1 = ClientInfo(("127.0.0.1", 5601), username="小明")
        i1.viewer_id = "viewer:1"
        i2 = ClientInfo(("127.0.0.1", 5602), username="小红")
        i2.viewer_id = "viewer:2"
        with rt.clients_lock:
            rt.clients[s1] = i1
            rt.clients[s2] = i2

        win._on_poll()
        self.assertTrue(win._kick_all_btn.isEnabled())
        self.assertEqual(len([r for r in win._client_rows if not r.isHidden()]), 2)
        self.assertFalse(win._client_rows[0].kick_btn.isHidden())

        ui_tid = threading.get_ident()
        kick_tids: list[int] = []
        orig_kick = rt.kick_client

        def _spy_kick(member_id: str, reason: str = "你已被房主移出房间", **kw: object) -> bool:
            kick_tids.append(threading.get_ident())
            return orig_kick(member_id, reason)

        with patch.object(rt, "kick_client", side_effect=_spy_kick):
            win._client_rows[0].kick_btn.click()
            self.assertTrue(_pump_until(lambda: not win._kicking_members))
        self.assertEqual(len(kick_tids), 1)
        self.assertNotEqual(kick_tids[0], ui_tid)
        with rt.clients_lock:
            self.assertEqual(len(rt.clients), 1)
        self.assertIn("移出房间", win._status_lbl.text())

        # 点击「全部踢出」但点取消：剩余观看者不受影响
        with patch(
            "cooppeek.ui.host_console.confirm_plain_question",
            return_value=QMessageBox.StandardButton.No,
        ):
            win._kick_all_btn.click()
        with rt.clients_lock:
            self.assertEqual(len(rt.clients), 1)

        # 点击「全部踢出」并确认：异步断开所有观看者且按钮恢复禁用
        kick_all_tids: list[int] = []
        orig_kick_all = rt.kick_all

        def _spy_kick_all(reason: str = "房主已清空房间", **kw: object) -> int:
            kick_all_tids.append(threading.get_ident())
            return orig_kick_all(reason)

        with (
            patch(
                "cooppeek.ui.host_console.confirm_plain_question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
            patch.object(rt, "kick_all", side_effect=_spy_kick_all),
        ):
            win._kick_all_btn.click()
            self.assertTrue(_pump_until(lambda: not win._kick_all_in_flight))
        self.assertEqual(len(kick_all_tids), 1)
        self.assertNotEqual(kick_all_tids[0], ui_tid)
        with rt.clients_lock:
            self.assertEqual(len(rt.clients), 0)
        self.assertFalse(win._kick_all_btn.isEnabled())

    def test_accounts_dialog_delete_revokes_active_sessions(self) -> None:
        import socket as _socket
        import tempfile

        from PySide6.QtWidgets import QMessageBox

        from cooppeek.host.client import ClientInfo
        from cooppeek.protocol.auth import AccountStore
        from cooppeek.ui.dialogs import AccountsDialog

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(str(Path(tmp.name) / "accounts.json"))
        ok, _ = store.register("alice", "secret123")
        self.assertTrue(ok)

        rt, _win = self._make_console()
        rt.accounts = store
        s1, c1 = _socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(c1.close)
        info = ClientInfo(("127.0.0.1", 5701), username="alice")
        info.viewer_id = "viewer:1"
        with rt.clients_lock:
            rt.clients[s1] = info

        dlg = AccountsDialog(
            store,
            on_account_deleted=lambda username: rt.drop_user_sessions(username),
        )
        self.addCleanup(dlg.close)
        dlg._list.setCurrentRow(0)
        with patch(
            "cooppeek.ui.dialogs.confirm_plain_question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            dlg._on_delete()
            self.assertTrue(_pump_until(lambda: not dlg._busy))

        self.assertEqual(store.list_users(), [])
        with rt.clients_lock:
            self.assertEqual(len(rt.clients), 0)
        self.assertIn("已断开 1 个在线连接", dlg._msg.text())

    def test_viewer_panel_kick_banner_and_manual_reconnect(self) -> None:
        from cooppeek.ui.viewer_panel import ViewerPanelWindow
        from cooppeek.viewer.channel import ChannelSnapshot

        panel = ViewerPanelWindow()
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(panel.close)

        reconnect_hits: list[bool] = []
        switch_hits: list[bool] = []
        panel.sig_reconnect_channel.connect(lambda: reconnect_hits.append(True))
        panel.sig_switch_account.connect(lambda: switch_hits.append(True))

        kicked_snap = ChannelSnapshot(
            name="开黑房",
            addr="127.0.0.1:5700",
            status="kicked",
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
            kicked=True,
            kick_code="kicked",
            kick_reason="房主暂时结束了本次观看",
        )
        panel.set_channels([kicked_snap], 0)
        self.assertFalse(panel.kick_banner.isHidden())
        self.assertTrue(panel.auth_banner.isHidden())
        self.assertTrue(panel.kick_banner.switch_btn.isHidden())
        self.assertEqual(panel.kick_banner.message_text(), "房主暂时结束了本次观看")
        panel.kick_banner.reconnect_btn.click()
        self.assertEqual(reconnect_hits, [True])

        revoked_snap = ChannelSnapshot(
            name="开黑房",
            addr="127.0.0.1:5700",
            status="kicked",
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
            kicked=True,
            kick_code="account_revoked",
            kick_reason="你的账号已被房主移除",
        )
        panel.set_channels([revoked_snap], 0)
        self.assertFalse(panel.kick_banner.isHidden())
        self.assertFalse(panel.kick_banner.switch_btn.isHidden())
        panel.kick_banner.switch_btn.click()
        self.assertEqual(switch_hits, [True])

    def test_auto_update_toggle_persists_update_check_section(self) -> None:
        rt, win = self._make_console()
        saved_calls: list[tuple[dict[str, Any], str | None]] = []

        def _fake_save(cfg: dict[str, Any], section: str | None = None) -> bool:
            saved_calls.append((cfg, section))
            return True

        with patch("cooppeek.ui.host_console.save_config", side_effect=_fake_save):
            win._on_toggle_auto_update(True)
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))

        self.assertTrue(rt.cfg["update_check"]["enabled"])
        self.assertEqual(len(saved_calls), 1)
        self.assertEqual(saved_calls[0][1], "update_check")
        self.assertTrue(saved_calls[0][0]["update_check"]["enabled"])
        self.assertIn("已开启", win._status_lbl.text())

    def test_manual_update_check_runs_on_worker_pool_and_deduplicates(self) -> None:
        _, win = self._make_console()
        started = threading.Event()
        release = threading.Event()
        worker_threads: list[int] = []
        results: list[dict[str, Any]] = []

        def _fake_check(role: str, **_kwargs: Any) -> dict[str, Any]:
            worker_threads.append(threading.get_ident())
            self.assertEqual(role, "host")
            self.assertTrue(_kwargs.get("force"))
            started.set()
            release.wait(timeout=2.0)
            return {
                "update": True,
                "source": "releases",
                "current": "3.0.0",
                "version": "3.1.0",
                "tag": "v3.1.0",
                "url": "https://github.com/18035613545/CoopPeek/releases/tag/v3.1.0",
            }

        with patch("cooppeek.ui.host_console.check_release", side_effect=_fake_check) as mock_chk:
            self.assertTrue(win._start_manual_update_check(lambda info: results.append(dict(info))))
            self.assertTrue(started.wait(timeout=2.0))
            self.assertFalse(win._start_manual_update_check(lambda _info: None))
            release.set()
            self.assertTrue(
                _pump_until(lambda: len(results) == 1 and not win._update_check_in_flight)
            )
            mock_chk.assert_called_once()

        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], threading.get_ident())
        self.assertTrue(results[0]["update"])
        self.assertFalse(win._update_btn.isHidden())
        self.assertIn("v3.1.0", win._update_btn.text())

    def test_topbar_pause_button_toggles_runtime_and_perf_pill(self) -> None:
        rt, win = self._make_console()
        self.assertFalse(rt.is_local_paused())
        self.assertTrue(win._pause_btn.isCheckable())
        self.assertFalse(win._pause_btn.isChecked())
        self.assertEqual(win._pause_btn.text(), "暂停画面")

        # 点击顶栏暂停按钮：更新 HostRuntime、勾选状态与性能徽章，保持按钮标签不变
        win._pause_btn.click()
        QApplication.processEvents()
        self.assertTrue(rt.is_local_paused())
        self.assertTrue(win._pause_btn.isChecked())
        self.assertEqual(win._pause_btn.text(), "暂停画面")
        self.assertEqual(win._pause_btn.property("variant"), "danger")
        self.assertEqual(win._perf_pill._raw_text, "已暂停共享")
        self.assertEqual(win._perf_pill._tone, "busy")

        # _on_poll 持续保持已暂停状态展示
        win._on_poll()
        self.assertEqual(win._perf_pill._raw_text, "已暂停共享")
        self.assertEqual(win._perf_pill._tone, "busy")
        self.assertEqual(win._pause_btn.text(), "暂停画面")

        # 外部恢复 runtime 后，_on_poll 自动同步按钮勾选态与性能徽章，标签保持固定
        rt.set_local_paused(False)
        win._on_poll()
        self.assertFalse(win._pause_btn.isChecked())
        self.assertEqual(win._pause_btn.text(), "暂停画面")
        self.assertEqual(win._pause_btn.property("variant"), "")
        self.assertNotEqual(win._perf_pill._raw_text, "已暂停共享")

    def test_tray_hide_on_close_menu_actions_and_explicit_quit(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["port"] = _free_port()
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        self.assertIsNotNone(bind_listener(rt))

        with (
            patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True),
            patch("cooppeek.ui.host_console.detect_lan_ipv4", return_value="192.168.1.25"),
        ):
            win = HostConsoleWindow(
                runtime=rt,
                monitors=["0: 全部屏幕 (1920x1080)"],
                enable_tray=True,
            )
            self.assertTrue(_pump_until(lambda: not win._lan_probe_in_flight))
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)

        def _cleanup_win() -> None:
            win.allow_close()
            win.close()

        self.addCleanup(_cleanup_win)
        self.assertIsNotNone(win._tray)
        self.assertIsNotNone(win._tray_menu)
        self.assertIsNotNone(win._act_toggle_window)
        self.assertIsNotNone(win._act_toggle_pause)
        self.assertIsNotNone(win._act_quit)
        assert win._tray is not None
        assert win._act_toggle_window is not None
        assert win._act_toggle_pause is not None
        assert win._act_quit is not None

        # 窗口内退出按钮与 Ctrl+Q 快捷键均具备无障碍元数据
        self.assertEqual(win._quit_btn.text(), "退出共享端")
        self.assertNotEqual(win._quit_btn.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertIn("Ctrl+Q", win._quit_btn.toolTip())
        self.assertIn("Ctrl+Q", win._quit_btn.accessibleDescription())
        self.assertEqual(win._quit_shortcut.key(), QKeySequence("Ctrl+Q"))
        self.assertEqual(win._quit_shortcut.context(), Qt.ShortcutContext.WindowShortcut)

        announce_calls: list[tuple[object, str, str, bool, bool]] = []

        def _record_announce(
            target: object,
            message: str,
            *,
            urgency: str = "polite",
            force: bool = False,
        ) -> bool:
            announce_calls.append((target, message, urgency, force, win.isVisible()))
            return True

        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            win.show()
            QApplication.processEvents()

            with (
                patch.object(win._tray, "showMessage") as mock_msg,
                patch("cooppeek.ui.host_console.get_announcer") as mock_get_announcer,
            ):
                mock_get_announcer.return_value.announce.side_effect = _record_announce

                # 1. 关闭窗口时隐藏到托盘：在窗口隐藏前播报无障碍状态，弹出一次性气泡提示，不关闭 HostRuntime
                win.close()
                QApplication.processEvents()
                self.assertFalse(win.isVisible())
                self.assertFalse(win._shutting_down)
                self.assertFalse(rt.stop_event.is_set())
                self.assertEqual(mock_msg.call_count, 1)
                self.assertEqual(win._act_toggle_window.text(), "显示共享控制台")
                self.assertEqual(len(announce_calls), 1)
                target, msg, urgency, force, was_visible = announce_calls[0]
                self.assertIs(target, win._status_lbl)
                self.assertIn("系统托盘", msg)
                self.assertEqual(urgency, "assertive")
                self.assertTrue(force)
                self.assertTrue(was_visible)

                # 2. 单击托盘图标恢复控制台窗口
                win._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
                QApplication.processEvents()
                self.assertTrue(win.isVisible())
                self.assertEqual(win._act_toggle_window.text(), "隐藏共享控制台")

                # 3. 再次关闭隐藏到托盘：不重复弹出视觉气泡，但每次均在隐藏前播报无障碍状态
                win.close()
                QApplication.processEvents()
                self.assertFalse(win.isVisible())
                self.assertEqual(mock_msg.call_count, 1)
                self.assertEqual(len(announce_calls), 2)
                self.assertIs(announce_calls[1][0], win._status_lbl)
                self.assertEqual(announce_calls[1][2], "assertive")
                self.assertTrue(announce_calls[1][3])
                self.assertTrue(announce_calls[1][4])

                # 4. 双击托盘图标恢复，再经 toggle_console 隐藏到托盘同样触发播报
                win._on_tray_activated(QSystemTrayIcon.ActivationReason.DoubleClick)
                QApplication.processEvents()
                self.assertTrue(win.isVisible())

                win.toggle_console()
                QApplication.processEvents()
                self.assertFalse(win.isVisible())
                self.assertEqual(mock_msg.call_count, 1)
                self.assertEqual(len(announce_calls), 3)
                self.assertTrue(announce_calls[2][4])

                win.show_console()
                QApplication.processEvents()
                self.assertTrue(win.isVisible())

                # 5. 托盘菜单暂停/恢复与顶栏按钮及 HostRuntime 双向同步，且勾选控件标签保持固定
                win._act_toggle_pause.trigger()
                QApplication.processEvents()
                self.assertTrue(rt.is_local_paused())
                self.assertTrue(win._pause_btn.isChecked())
                self.assertEqual(win._pause_btn.text(), "暂停画面")
                self.assertTrue(win._act_toggle_pause.isChecked())
                self.assertEqual(win._act_toggle_pause.text(), "暂停画面共享")

                win._act_toggle_pause.trigger()
                QApplication.processEvents()
                self.assertFalse(rt.is_local_paused())
                self.assertFalse(win._pause_btn.isChecked())
                self.assertEqual(win._pause_btn.text(), "暂停画面")
                self.assertFalse(win._act_toggle_pause.isChecked())
                self.assertEqual(win._act_toggle_pause.text(), "暂停画面共享")

                # 6. 显式点击托盘「退出」放行关闭、隐藏托盘并调用 app.quit()，重复触发保持幂等
                app = QApplication.instance()
                assert app is not None
                with (
                    patch.object(win._tray, "hide") as mock_tray_hide,
                    patch.object(app, "quit") as mock_quit,
                ):
                    win._act_quit.trigger()
                    win._quit_btn.click()
                    win._quit_shortcut.activated.emit()
                    QApplication.processEvents()
                    self.assertTrue(win._force_close)
                    self.assertTrue(win._shutting_down)
                    self.assertFalse(win.isVisible())
                    self.assertGreaterEqual(mock_tray_hide.call_count, 1)
                    mock_quit.assert_called_once()

    def test_in_window_quit_button_ctrl_q_shortcut_and_compact_layout(self) -> None:
        for trigger_kind in ("button", "shortcut"):
            with self.subTest(trigger=trigger_kind):
                cfg = copy.deepcopy(DEFAULT_CONFIG)
                cfg["host"]["port"] = _free_port()
                rt = HostRuntime(cfg, accounts=None)
                self.addCleanup(rt.shutdown)
                self.assertIsNotNone(bind_listener(rt))

                with (
                    patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True),
                    patch("cooppeek.ui.host_console.detect_lan_ipv4", return_value="192.168.1.25"),
                ):
                    win = HostConsoleWindow(
                        runtime=rt,
                        monitors=["0: 全部屏幕 (1920x1080)"],
                        enable_tray=True,
                    )
                    self.assertTrue(_pump_until(lambda: not win._lan_probe_in_flight))
                win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)

                def _cleanup(w: HostConsoleWindow = win) -> None:
                    w.allow_close()
                    w.close()

                self.addCleanup(_cleanup)

                with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
                    win.show()
                    # 验证紧凑横向导航模式下退出按钮可见且无裁切
                    win.resize(640, 480)
                    QApplication.processEvents()
                    self.assertTrue(win._quit_btn.isVisibleTo(win))
                    self.assertGreaterEqual(
                        win._quit_btn.width(),
                        win._quit_btn.fontMetrics().horizontalAdvance(win._quit_btn.text()),
                    )

                    app = QApplication.instance()
                    assert app is not None
                    assert win._tray is not None
                    with (
                        patch.object(win._tray, "hide") as mock_tray_hide,
                        patch.object(app, "quit") as mock_quit,
                    ):
                        if trigger_kind == "button":
                            win._quit_btn.click()
                        else:
                            self.assertTrue(win._quit_shortcut.isEnabled())
                            self.assertIs(win._quit_shortcut.parent(), win)
                            self.assertEqual(win._quit_shortcut.key(), QKeySequence("Ctrl+Q"))
                            self.assertEqual(
                                win._quit_shortcut.context(),
                                Qt.ShortcutContext.WindowShortcut,
                            )
                            win._quit_shortcut.activated.emit()
                        QApplication.processEvents()
                        self.assertTrue(win._force_close)
                        self.assertTrue(win._shutting_down)
                        self.assertFalse(win.isVisible())
                        self.assertGreaterEqual(mock_tray_hide.call_count, 1)
                        mock_quit.assert_called_once()

    def test_no_tray_environment_closes_normally(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["port"] = _free_port()
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        self.assertIsNotNone(bind_listener(rt))

        with (
            patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False),
            patch("cooppeek.ui.host_console.detect_lan_ipv4", return_value="192.168.1.25"),
        ):
            win = HostConsoleWindow(
                runtime=rt,
                monitors=["0: 全部屏幕 (1920x1080)"],
                enable_tray=True,
            )
            self.assertTrue(_pump_until(lambda: not win._lan_probe_in_flight))
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.assertIsNone(win._tray)
        self.assertFalse(win.is_tray_available())

        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            win.show()
            QApplication.processEvents()
            win.close()
            QApplication.processEvents()
            self.assertTrue(win._shutting_down)
            self.assertFalse(win.isVisible())

    def test_run_host_gui_configures_quit_on_last_window_closed_for_tray_mode(self) -> None:
        class _FakeSignal:
            def __init__(self) -> None:
                self.callbacks: list[Callable[[], None]] = []

            def connect(self, cb: Callable[[], None]) -> None:
                self.callbacks.append(cb)

        class _FakeApp:
            def __init__(self) -> None:
                self.quit_on_last: bool | None = None
                self.aboutToQuit = _FakeSignal()

            def setQuitOnLastWindowClosed(self, enabled: bool) -> None:
                self.quit_on_last = bool(enabled)

            def exec(self) -> int:
                return 0

        for tray_avail, expected_quit_on_last in ((True, False), (False, True)):
            with self.subTest(tray_available=tray_avail):
                cfg = copy.deepcopy(DEFAULT_CONFIG)
                cfg["host"]["port"] = _free_port()
                rt = HostRuntime(cfg, accounts=None)
                self.addCleanup(rt.shutdown)
                fake_app = _FakeApp()
                created_wins: list[HostConsoleWindow] = []
                orig_init = HostConsoleWindow.__init__

                def _capture_win(
                    self_win: HostConsoleWindow, *args: object, **kwargs: object
                ) -> None:
                    orig_init(self_win, *args, **kwargs)  # type: ignore[arg-type]
                    self_win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                    created_wins.append(self_win)

                with (
                    patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=tray_avail),
                    patch("cooppeek.ui.host_console.ensure_qt_app", return_value=fake_app),
                    patch("cooppeek.ui.host_console.detect_lan_ipv4", return_value="192.168.1.25"),
                    patch("cooppeek.ui.host_console.start_background_check"),
                    patch.object(HostConsoleWindow, "__init__", _capture_win),
                ):
                    rc = run_host_gui(rt)
                self.assertEqual(rc, 0)
                self.assertEqual(fake_app.quit_on_last, expected_quit_on_last)
                self.assertEqual(len(created_wins), 1)
                self.assertEqual(len(fake_app.aboutToQuit.callbacks), 1)

                # 模拟应用退出信号，确保控制台与 HostRuntime 均被干净关闭
                fake_app.aboutToQuit.callbacks[0]()
                self.assertTrue(created_wins[0]._shutting_down)
                self.assertTrue(rt.stop_event.is_set())

    def test_frp_controls_scoped_visibility_and_reset_on_mode_switch(self) -> None:
        rt, win = self._make_console(
            listen_host="127.0.0.1",
            connection_mode="local",
            public_addr="frp.example.test:20001",
        )

        # 1) 本机测试且 frpc 停止：隐藏自检按钮、_net_pill 和 _frp_pill
        self.assertTrue(win._probe_btn.isHidden())
        self.assertTrue(win._net_pill.isHidden())
        self.assertTrue(win._frp_pill.isHidden())

        # 2) 切换到局域网且 frpc 停止：仍然隐藏三项 FRP 控件
        with patch("cooppeek.host.server.save_config", return_value=True):
            self._select_mode(win, "lan")
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertTrue(win._probe_btn.isHidden())
        self.assertTrue(win._net_pill.isHidden())
        self.assertTrue(win._frp_pill.isHidden())

        # 3) 切换到 frp 模式：即使 frpc 未启动也显示三项 FRP 控件
        with patch("cooppeek.host.server.save_config", return_value=True):
            self._select_mode(win, "frp")
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertFalse(win._probe_btn.isHidden())
        self.assertFalse(win._net_pill.isHidden())
        self.assertFalse(win._frp_pill.isHidden())

        # 4) 在 frp 模式下置入非中性网络状态，随后切回 local：重置为“未自检”中性态并重新隐藏
        rt.set_net_status("ok", "frp.example.test:20001 TLS 回连握手成功")
        win._on_poll()
        self.assertEqual(win._net_pill._tone, "online")
        with patch("cooppeek.host.server.save_config", return_value=True):
            self._select_mode(win, "local")
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertEqual(win._net_pill._tone, "neutral")
        self.assertEqual(win._net_pill._raw_text, "未自检")
        self.assertEqual(rt.get_snapshot()["net_status"]["state"], "unknown")
        self.assertTrue(win._probe_btn.isHidden())
        self.assertTrue(win._net_pill.isHidden())
        self.assertTrue(win._frp_pill.isHidden())

        # 5) 即使处于 local 模式，只要 frpc 正在运行也显示三项 FRP 控件
        with patch.object(rt.frp, "is_running", return_value=True):
            win._on_poll()
        self.assertFalse(win._probe_btn.isHidden())
        self.assertFalse(win._net_pill.isHidden())
        self.assertFalse(win._frp_pill.isHidden())

    def test_probe_tunnel_immediately_shows_busy_pill_and_disables_button(self) -> None:
        rt, win = self._make_console(
            listen_host="127.0.0.1",
            connection_mode="frp",
            public_addr="frp.example.test:20001",
        )
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def _slow_connect(addr: tuple[str, int], timeout: float = 8.0) -> socket.socket:
            del addr, timeout
            entered.set()
            release.wait(timeout=3.0)
            raise OSError("simulated 8s timeout")

        with (
            patch.object(rt.frp, "is_running", return_value=True),
            patch("cooppeek.ui.host_console.save_config", return_value=True),
            patch("cooppeek.host.server.socket.create_connection", side_effect=_slow_connect),
        ):
            win._on_poll()
            self.assertFalse(win._probe_btn.isHidden())
            self.assertTrue(win._probe_btn.isEnabled())
            self.assertEqual(win._probe_btn.text(), "连通性自检")

            t0 = time.monotonic()
            win._probe_btn.click()
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.assertLess(elapsed_ms, 500.0)
            self.assertEqual(win._net_pill._tone, "busy")
            self.assertFalse(win._probe_btn.isEnabled())
            self.assertEqual(win._probe_btn.text(), "自检中…")
            self.assertTrue(entered.wait(timeout=2.0))

            # 释放探测后，轮询同步失败结果并重新启用按钮
            release.set()
            self.assertTrue(
                _pump_until(lambda: rt.get_snapshot()["net_status"]["state"] == "fail", timeout=2.0)
            )
            win._on_poll()
            self.assertEqual(win._net_pill._tone, "error")
            self.assertTrue(win._probe_btn.isEnabled())
            self.assertEqual(win._probe_btn.text(), "连通性自检")
            self.assertTrue(_pump_until(lambda: win._pending_config_saves == 0))

    def test_frp_import_align_and_toggle_sync_connection_mode_and_loopback_listener(self) -> None:
        lan_port = _free_port()
        aligned_port = _free_port()
        rt, win = self._make_console(
            listen_host="0.0.0.0",
            connection_mode="lan",
            port=lan_port,
        )
        self.assertEqual(win._current_connection_mode(), "lan")
        self.assertEqual(rt.bound_addr, "0.0.0.0")

        # 1) 从 lan 模式导入有效 frpc 配置：自动切换 _conn_mode_combo 至 frp 并重绑 127.0.0.1
        snippet = f"""
            serverAddr = "frp.sync.test"
            [auth]
            token = "tok-sync-001"
            [[proxies]]
            name = "2001"
            localPort = {aligned_port}
            remotePort = 25001
        """
        win._frp_paste_in.setPlainText(snippet)
        with (
            patch("cooppeek.ui.host_console.save_config", return_value=True),
            patch("cooppeek.host.server.save_config", return_value=True),
        ):
            win._on_import_frpc_config()
            self.assertTrue(
                _pump_until(lambda: not win._rebind_in_flight and win._pending_config_saves == 0)
            )
        self.assertEqual(win._current_connection_mode(), "frp")
        self.assertEqual(rt.cfg["host"]["connection_mode"], "frp")
        self.assertEqual(rt.cfg["host"]["listen_host"], "127.0.0.1")
        self.assertEqual(rt.bound_addr, "127.0.0.1")
        self.assertFalse(win._probe_btn.isHidden())

        # 2) 先切回 lan 模式，再点击“一键对齐监听端口”：绑定 127.0.0.1:<aligned_port> 并置 connection_mode=frp
        with patch("cooppeek.host.server.save_config", return_value=True):
            self._select_mode(win, "lan")
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertEqual(rt.bound_addr, "0.0.0.0")
        self.assertEqual(win._pending_frp_local_port, aligned_port)

        with patch("cooppeek.host.server.save_config", return_value=True):
            win._on_align_frp_port()
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertEqual(win._current_connection_mode(), "frp")
        self.assertEqual(rt.cfg["host"]["connection_mode"], "frp")
        self.assertEqual(rt.cfg["host"]["listen_host"], "127.0.0.1")
        self.assertEqual(rt.cfg["host"]["port"], aligned_port)
        self.assertEqual(rt.bound_addr, "127.0.0.1")

        # 3) 再次切回 lan 模式后启动 frpc：自动同步 connection_mode=frp 并重绑 127.0.0.1；停止 frpc 重置 _net_pill
        with patch("cooppeek.host.server.save_config", return_value=True):
            self._select_mode(win, "lan")
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))
        self.assertEqual(rt.bound_addr, "0.0.0.0")

        frp_running = [False]

        def _fake_start() -> tuple[bool, str]:
            frp_running[0] = True
            return True, "frpc 已启动（隧道: 2001）"

        def _fake_stop() -> str:
            frp_running[0] = False
            return "frpc 已停止"

        with (
            patch.object(rt.frp, "is_running", side_effect=lambda: frp_running[0]),
            patch.object(rt.frp, "start", side_effect=_fake_start),
            patch.object(rt.frp, "stop", side_effect=_fake_stop),
            patch("cooppeek.ui.host_console.save_config", return_value=True),
            patch("cooppeek.host.server.save_config", return_value=True),
        ):
            win._on_toggle_frp()
            self.assertTrue(
                _pump_until(
                    lambda: (
                        not win._frp_toggle_in_flight
                        and not win._rebind_in_flight
                        and win._pending_config_saves == 0
                    )
                )
            )
            self.assertEqual(win._current_connection_mode(), "frp")
            self.assertEqual(rt.cfg["host"]["connection_mode"], "frp")
            self.assertEqual(rt.cfg["host"]["listen_host"], "127.0.0.1")
            self.assertEqual(rt.bound_addr, "127.0.0.1")

            # 隧道运行时先置 ok，停止隧道后应重置为“未自检”中性态
            rt.set_net_status("ok", "frp.sync.test:25001 TLS 回连握手成功")
            win._on_poll()
            self.assertEqual(win._net_pill._tone, "online")

            win._on_toggle_frp()
            self.assertTrue(
                _pump_until(
                    lambda: not win._frp_toggle_in_flight and win._pending_config_saves == 0
                )
            )
            self.assertEqual(win._net_pill._tone, "neutral")
            self.assertEqual(win._net_pill._raw_text, "未自检")
            self.assertEqual(rt.get_snapshot()["net_status"]["state"], "unknown")

    def test_conn_mode_arrow_navigation_previews_without_rebind_until_explicit_apply(self) -> None:
        """WCAG 2.2 SC 3.2.2：方向键浏览连接模式不得触发热重绑或丢焦点，点击应用按钮才提交。"""
        rt, win = self._make_console(lan_ip="192.168.1.42")
        win.show()
        win.activateWindow()
        win._conn_mode_combo.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._conn_mode_combo)
        self.assertEqual(win._current_connection_mode(), "local")
        self.assertEqual(win._apply_listen_btn.text(), "应用监听设置")
        self.assertFalse(win._apply_listen_btn.property("variant"))

        with (
            patch.object(win, "_apply_listen_target", wraps=win._apply_listen_target) as mock_apply,
            patch("cooppeek.ui.host_console.detect_lan_ipv4_list", return_value=["192.168.1.42"]),
        ):
            # 按 Down 切至 lan：仅更新预览引导与待生效提示，不触发重绑、不禁用、不丢焦点
            QTest.keyClick(win._conn_mode_combo, Qt.Key.Key_Down)
            QApplication.processEvents()
            self.assertEqual(win._current_connection_mode(), "lan")
            self.assertEqual(mock_apply.call_count, 0)
            self.assertFalse(win._rebind_in_flight)
            self.assertTrue(win._conn_mode_combo.isEnabled())
            self.assertIs(win.focusWidget(), win._conn_mode_combo)
            self.assertFalse(win._lan_helper_frame.isHidden())
            self.assertEqual(rt.bound_addr, "127.0.0.1")
            self.assertIn("未生效", win._apply_listen_btn.text())
            self.assertEqual(win._apply_listen_btn.property("variant"), "primary")

            # 再按 Down 切至 frp：仍不触发重绑，FRP 引导展开，焦点仍在下拉框
            QTest.keyClick(win._conn_mode_combo, Qt.Key.Key_Down)
            QApplication.processEvents()
            self.assertEqual(win._current_connection_mode(), "frp")
            self.assertEqual(mock_apply.call_count, 0)
            self.assertTrue(win._conn_mode_combo.isEnabled())
            self.assertIs(win.focusWidget(), win._conn_mode_combo)
            self.assertTrue(win._lan_helper_frame.isHidden())
            self.assertFalse(win._frp_helper_frame.isHidden())

            # 按两次 Up 回到 local：待生效标记清除
            QTest.keyClick(win._conn_mode_combo, Qt.Key.Key_Up)
            QTest.keyClick(win._conn_mode_combo, Qt.Key.Key_Up)
            QApplication.processEvents()
            self.assertEqual(win._current_connection_mode(), "local")
            self.assertEqual(mock_apply.call_count, 0)
            self.assertEqual(win._apply_listen_btn.text(), "应用监听设置")
            self.assertEqual(win._apply_listen_btn.property("variant"), "")

        # 显式选择 lan + 新端口并激活“应用监听设置”：先迁移焦点再禁用监听控件，随后完成提交
        new_port = _free_port()
        gate = threading.Event()
        orig_rebind = rt.rebind_listener

        def _gated_rebind(*args: Any, **kwargs: Any) -> tuple[bool, str]:
            gate.wait(timeout=2.0)
            return orig_rebind(*args, **kwargs)

        with (
            patch("cooppeek.host.server.save_config", return_value=True),
            patch.object(rt, "rebind_listener", side_effect=_gated_rebind),
        ):
            self._select_mode(win, "lan", apply=False)
            win._port_spin.setValue(new_port)
            self.assertIn("未生效", win._apply_listen_btn.text())
            win._apply_listen_btn.setFocus(Qt.FocusReason.TabFocusReason)
            QApplication.processEvents()
            self.assertIs(win.focusWidget(), win._apply_listen_btn)

            win._apply_listen_btn.click()
            QApplication.processEvents()
            self.assertTrue(win._rebind_in_flight)
            self.assertFalse(win._apply_listen_btn.isEnabled())
            focused = win.focusWidget()
            self.assertIsNotNone(focused)
            assert focused is not None
            self.assertTrue(focused.isEnabled())
            self.assertIsNot(focused, win._apply_listen_btn)
            self.assertIsNot(focused, win._conn_mode_combo)

            gate.set()
            self.assertTrue(_pump_until(lambda: not win._rebind_in_flight))

        self.assertEqual(rt.bound_addr, "0.0.0.0")
        self.assertEqual(rt.cfg["host"]["connection_mode"], "lan")
        self.assertEqual(rt.cfg["host"]["port"], new_port)
        self.assertEqual(win._apply_listen_btn.text(), "应用监听设置")
        self.assertEqual(win._apply_listen_btn.property("variant"), "")

    def test_host_console_async_buttons_and_banners_relocate_focus_before_disable_or_hide(
        self,
    ) -> None:
        """WCAG 2.2 SC 2.4.3：异步禁用按钮与折叠横幅在禁用/隐藏前必须安全迁移焦点且不抢外部焦点。"""
        rt, win = self._make_console(lan_ip="192.168.1.42")
        win.show()
        win.activateWindow()
        QApplication.processEvents()

        # 1) _invite_warn_frame 隐藏时，内部按钮焦点应迁回房卡逻辑控件
        win._show_invite_warning("测试告警", show_lan_btn=True, show_frp_btn=True)
        win._warn_enable_lan_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._warn_enable_lan_btn)
        win._hide_invite_warning()
        QApplication.processEvents()
        focused = win.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.isEnabled())
        self.assertFalse(win._invite_warn_frame.isAncestorOf(focused))

        # 外部焦点在 _room_name_in 时隐藏横幅不得抢占焦点
        win._show_invite_warning("测试告警2", show_lan_btn=True)
        win._room_name_in.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        win._hide_invite_warning()
        self.assertIs(win.focusWidget(), win._room_name_in)

        # 2) _lan_helper_frame 隐藏时，内部按钮焦点应迁回房卡逻辑控件
        self._select_mode(win, "lan", apply=False)
        QApplication.processEvents()
        self.assertFalse(win._lan_helper_frame.isHidden())
        win._fill_lan_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._fill_lan_btn)
        self._select_mode(win, "local", apply=False)
        QApplication.processEvents()
        self.assertTrue(win._lan_helper_frame.isHidden())
        focused = win.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.isEnabled())
        self.assertFalse(win._lan_helper_frame.isAncestorOf(focused))

        # 3) _frp_helper_frame 隐藏时，内部按钮焦点应迁回房卡逻辑控件
        self._select_mode(win, "frp", apply=False)
        QApplication.processEvents()
        self.assertFalse(win._frp_helper_frame.isHidden())
        win._frp_helper_open_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._frp_helper_open_btn)
        self._select_mode(win, "local", apply=False)
        QApplication.processEvents()
        self.assertTrue(win._frp_helper_frame.isHidden())
        focused = win.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.isEnabled())
        self.assertFalse(win._frp_helper_frame.isAncestorOf(focused))

        # 4) _diag_btn 异步导出禁用前迁移焦点至侧栏相邻控件
        diag_gate = threading.Event()

        def _gated_diag(*_args: Any, **_kwargs: Any) -> Path:
            diag_gate.wait(timeout=2.0)
            return Path("diag.zip")

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch(
                    "cooppeek.ui.host_console.QFileDialog.getExistingDirectory",
                    return_value=tmpdir,
                ),
                patch("cooppeek.ui.host_console.build_report_zip", side_effect=_gated_diag),
            ):
                win._diag_btn.setFocus(Qt.FocusReason.TabFocusReason)
                QApplication.processEvents()
                self.assertIs(win.focusWidget(), win._diag_btn)
                win._on_export_diag()
                QApplication.processEvents()
                self.assertFalse(win._diag_btn.isEnabled())
                focused = win.focusWidget()
                self.assertIsNotNone(focused)
                assert focused is not None
                self.assertTrue(focused.isEnabled())
                self.assertIsNot(focused, win._diag_btn)
                diag_gate.set()
                self.assertTrue(_pump_until(lambda: not win._diag_export_in_flight))

        # 5) 切到内网穿透页：_frp_port_warn_frame 隐藏与 _frp_toggle_btn 禁用前迁移焦点
        win._select_page(3)
        QApplication.processEvents()
        win._frp_port_warn_frame.setVisible(True)
        win._frp_align_port_btn.setFocus(Qt.FocusReason.TabFocusReason)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._frp_align_port_btn)
        win._set_frp_port_warn_visible(False)
        QApplication.processEvents()
        focused = win.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.isEnabled())
        self.assertFalse(win._frp_port_warn_frame.isAncestorOf(focused))

        frp_gate = threading.Event()

        def _gated_frp_start() -> tuple[bool, str]:
            frp_gate.wait(timeout=2.0)
            return False, "cancelled"

        with (
            patch.object(rt.frp, "is_running", return_value=False),
            patch.object(rt.frp, "start", side_effect=_gated_frp_start),
            patch("cooppeek.ui.host_console.save_config", return_value=True),
        ):
            win._frp_toggle_btn.setFocus(Qt.FocusReason.TabFocusReason)
            QApplication.processEvents()
            self.assertIs(win.focusWidget(), win._frp_toggle_btn)
            win._on_toggle_frp()
            QApplication.processEvents()
            self.assertFalse(win._frp_toggle_btn.isEnabled())
            focused = win.focusWidget()
            self.assertIsNotNone(focused)
            assert focused is not None
            self.assertTrue(focused.isEnabled())
            self.assertIsNot(focused, win._frp_toggle_btn)
            frp_gate.set()
            self.assertTrue(
                _pump_until(
                    lambda: not win._frp_toggle_in_flight and win._pending_config_saves == 0
                )
            )

    def test_client_metric_row_accessible_names_and_name_changed_notifications(self) -> None:
        from PySide6.QtGui import QAccessible, QAccessibleEvent

        from cooppeek.ui.widgets import ClientMetricRow

        row = ClientMetricRow()
        row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(row.close)

        recorded: list[tuple[object, QAccessible.Event]] = []

        def _fake_update(ev: QAccessibleEvent) -> None:
            recorded.append((ev.object(), ev.type()))

        # 1) 首次初始化填充不应向辅助技术刷屏 NameChanged，但应设置完整的行与按钮无障碍名
        with patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update):
            row.update_data(
                "小明",
                "10.0.0.1:5001",
                "01:12",
                "2.4 Mbps",
                "12.5 MB",
                "正常",
                True,
                tone="online",
                member_id="viewer:1",
            )
        self.assertEqual(row.accessibleName(), "小明，10.0.0.1:5001，2.4 Mbps，正常")
        self.assertEqual(row.kick_btn.accessibleName(), "踢出观看者 小明")
        self.assertEqual(recorded, [])

        # 2) 1 秒定时轮询数据未变时，严禁重复派发 NameChanged
        with patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update):
            row.update_data(
                "小明",
                "10.0.0.1:5001",
                "01:13",
                "2.4 Mbps",
                "12.8 MB",
                "正常",
                True,
                tone="online",
                member_id="viewer:1",
            )
        self.assertEqual(recorded, [])

        # 3) 码率/连接质量变化时，仅派发行级 NameChanged（不误触发未变的 kick_btn）
        with patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update):
            row.update_data(
                "小明",
                "10.0.0.1:5001",
                "01:14",
                "0.8 Mbps",
                "13.0 MB",
                "卡顿",
                False,
                tone="error",
                member_id="viewer:1",
            )
        self.assertEqual(row.accessibleName(), "小明，10.0.0.1:5001，0.8 Mbps，卡顿")
        row_and_btn_events = [item for item in recorded if item[0] in (row, row.kick_btn)]
        self.assertEqual(row_and_btn_events, [(row, QAccessible.Event.NameChanged)])

        # 4) set_kick_pending 切换踢出中/恢复态时同步按钮文案、启用态、无障碍名并派发 NameChanged
        recorded.clear()
        with patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update):
            row.set_kick_pending(True)
        self.assertFalse(row.kick_btn.isEnabled())
        self.assertEqual(row.kick_btn.text(), "踢出中…")
        self.assertEqual(row.kick_btn.accessibleName(), "正在踢出观看者 小明")
        self.assertEqual(recorded, [(row.kick_btn, QAccessible.Event.NameChanged)])

        recorded.clear()
        with patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update):
            row.set_kick_pending(False)
        self.assertTrue(row.kick_btn.isEnabled())
        self.assertEqual(row.kick_btn.text(), "踢出")
        self.assertEqual(row.kick_btn.accessibleName(), "踢出观看者 小明")
        self.assertEqual(recorded, [(row.kick_btn, QAccessible.Event.NameChanged)])

    def test_client_rows_keyed_identity_focus_stability_and_tab_order(self) -> None:
        from PySide6.QtTest import QTest

        _rt, win = self._make_console()
        win.show()
        QApplication.processEvents()

        row1 = (
            "小明",
            "10.0.0.1:5001",
            "01:00",
            "2.0 Mbps",
            "10 MB",
            "正常",
            True,
            "online",
            "",
            "v:1",
        )
        row2 = (
            "小红",
            "10.0.0.2:5002",
            "01:00",
            "1.8 Mbps",
            "9 MB",
            "正常",
            True,
            "online",
            "",
            "v:2",
        )
        row3 = (
            "阿杰",
            "10.0.0.3:5003",
            "01:00",
            "1.5 Mbps",
            "8 MB",
            "正常",
            True,
            "online",
            "",
            "v:3",
        )

        win.set_clients([row1, row2, row3])
        QApplication.processEvents()
        self.assertEqual([r.member_id for r in win._client_rows], ["v:1", "v:2", "v:3"])
        target_row = win._client_rows[1]
        target_row.kick_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), target_row.kick_btn)

        # 前序观看者离开后，已聚焦的「小红」行控件实例与焦点必须保持不变，不得错绑到「阿杰」
        win.set_clients([row2, row3])
        QApplication.processEvents()
        self.assertEqual([r.member_id for r in win._client_rows], ["v:2", "v:3"])
        self.assertIs(win._client_rows[0], target_row)
        self.assertIs(win.focusWidget(), target_row.kick_btn)
        self.assertEqual(target_row.kick_btn.accessibleName(), "踢出观看者 小红")

        # 校验 _kick_all_btn -> v:2.kick_btn -> v:3.kick_btn 的 Tab 顺序（WCAG G59）
        win._kick_all_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._kick_all_btn)
        QTest.keyClick(win._kick_all_btn, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._client_rows[0].kick_btn)
        QTest.keyClick(win._client_rows[0].kick_btn, Qt.Key.Key_Tab)
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._client_rows[1].kick_btn)

        # 兼容无 member_id 的旧 7 元组与重复 (name, addr)，不得发生键碰撞
        legacy_a = ("访客", "10.0.0.9:6001", "00:10", "500 KB/s", "1 MB", "正常", True)
        legacy_b = ("访客", "10.0.0.9:6001", "00:12", "600 KB/s", "2 MB", "正常", True)
        win.set_clients([legacy_a, legacy_b])
        QApplication.processEvents()
        self.assertEqual(len(win._client_rows), 2)
        self.assertEqual(win._client_rows[0]._rate.text(), "500 KB/s")
        self.assertEqual(win._client_rows[1]._rate.text(), "600 KB/s")

    def test_client_rows_focus_relocation_on_remove_kick_and_no_focus_steal(self) -> None:
        from PySide6.QtGui import QAccessible, QAccessibleEvent
        from PySide6.QtWidgets import QMessageBox

        rt, win = self._make_console()
        win.show()
        QApplication.processEvents()

        row1 = (
            "小明",
            "10.0.0.1:5001",
            "01:00",
            "2.0 Mbps",
            "10 MB",
            "正常",
            True,
            "online",
            "",
            "v:1",
        )
        row2 = (
            "小红",
            "10.0.0.2:5002",
            "01:00",
            "1.8 Mbps",
            "9 MB",
            "正常",
            True,
            "online",
            "",
            "v:2",
        )

        # 1) 移除当前聚焦的行：焦点迁至相邻可见启用 kick_btn
        win.set_clients([row1, row2])
        QApplication.processEvents()
        row1_widget, row2_widget = win._client_rows
        row1_widget.kick_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), row1_widget.kick_btn)

        win.set_clients([row2])
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), row2_widget.kick_btn)

        # 2) 移除最后一名观看者：_kick_all_btn 随之禁用，焦点必须迁至概览页兜底按钮而非已禁用控件
        win.set_clients([])
        QApplication.processEvents()
        self.assertFalse(win._kick_all_btn.isEnabled())
        focused = win.focusWidget()
        self.assertIsNotNone(focused)
        assert focused is not None
        self.assertTrue(focused.isEnabled())
        self.assertIsNot(focused, win._kick_all_btn)

        # 3) _on_kick_client 发起踢出前先迁移焦点，并同步踢出中无障碍名与 NameChanged
        win.set_clients([row1, row2])
        QApplication.processEvents()
        r1, r2 = win._client_rows
        r1.kick_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), r1.kick_btn)

        gate = threading.Event()
        recorded: list[tuple[object, QAccessible.Event]] = []

        def _fake_update(ev: QAccessibleEvent) -> None:
            recorded.append((ev.object(), ev.type()))

        def _blocking_kick(_mid: str, *_args: object, **_kw: object) -> bool:
            gate.wait(timeout=2.0)
            return True

        try:
            with (
                patch.object(rt, "kick_client", side_effect=_blocking_kick),
                patch.object(QAccessible, "updateAccessibility", side_effect=_fake_update),
            ):
                win._on_kick_client("v:1")
                QApplication.processEvents()
                self.assertFalse(r1.kick_btn.isEnabled())
                self.assertEqual(r1.kick_btn.accessibleName(), "正在踢出观看者 小明")
                self.assertIn((r1.kick_btn, QAccessible.Event.NameChanged), recorded)
                self.assertIs(win.focusWidget(), r2.kick_btn)
        finally:
            gate.set()
            self.assertTrue(_pump_until(lambda: not win._kicking_members))

        # 4) _on_kick_all 确认后在禁用 _kick_all_btn 前先迁移焦点
        win.set_clients([row1, row2])
        QApplication.processEvents()
        win._kick_all_btn.setFocus()
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._kick_all_btn)

        gate_all = threading.Event()

        def _blocking_kick_all(*_args: object, **_kw: object) -> int:
            gate_all.wait(timeout=2.0)
            return 2

        try:
            with (
                patch(
                    "cooppeek.ui.host_console.confirm_plain_question",
                    return_value=QMessageBox.StandardButton.Yes,
                ),
                patch.object(rt, "kick_all", side_effect=_blocking_kick_all),
            ):
                win._on_kick_all()
                QApplication.processEvents()
                self.assertFalse(win._kick_all_btn.isEnabled())
                focused_after_all = win.focusWidget()
                self.assertIsNotNone(focused_after_all)
                assert focused_after_all is not None
                self.assertIsNot(focused_after_all, win._kick_all_btn)
                self.assertTrue(focused_after_all.isEnabled())
        finally:
            gate_all.set()
            self.assertTrue(_pump_until(lambda: not win._kick_all_in_flight))

        # 5) 焦点位于观看者列表外时，列表更新与清空严禁抢走焦点
        win.set_clients([row1, row2])
        QApplication.processEvents()
        win._room_name_in.setFocus()
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._room_name_in)
        win.set_clients([row2])
        win.set_clients([])
        QApplication.processEvents()
        self.assertIs(win.focusWidget(), win._room_name_in)


if __name__ == "__main__":
    unittest.main()
