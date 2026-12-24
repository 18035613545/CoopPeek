# -*- coding: utf-8 -*-
"""FrpManager 脱敏、Sakura 凭据校验与进程存活性复位测试。"""

import copy
import io
import os
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.frp import FrpManager, sanitize_secret


class _BlockingPipe:
    """模拟持续打开的 frpc stdout 管道，支持按需写入日志行与关闭。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._lines: list[str] = []
        self._closed = False

    def push(self, line: str) -> None:
        with self._cond:
            self._lines.append(line)
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def __iter__(self) -> "_BlockingPipe":
        return self

    def __next__(self) -> str:
        with self._cond:
            while not self._lines and not self._closed:
                self._cond.wait(timeout=0.05)
            if self._lines:
                return self._lines.pop(0)
            raise StopIteration


class TestFrpManager(unittest.TestCase):
    def test_sanitize_secret_replaces_token_in_message(self) -> None:
        secret = "secret-token-12345"
        out = sanitize_secret("连接失败 token=%s 请检查" % secret, secret)
        self.assertNotIn(secret, out)
        self.assertIn("连接失败", out)
        self.assertEqual(sanitize_secret("plain", ""), "plain")

    def test_missing_sakura_credentials_rejected(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = ""
        cfg["host"]["frp"]["tunnel_ids"] = ""
        mgr = FrpManager(cfg)
        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch.object(mgr, "_resolve_sakura_credentials", return_value=("", "")),
        ):
            ok, msg = mgr.start()
        self.assertFalse(ok)
        self.assertIn("token", msg)

    def test_external_running_latch_clears_when_service_exits(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        mgr = FrpManager(cfg)
        with patch.object(mgr, "_sakura_service_running", return_value=True):
            ok, msg = mgr.start()
            self.assertTrue(ok)
            self.assertIn("SakuraFrpService", msg)
            self.assertTrue(mgr.is_running())

        # 让缓存 TTL 过期，确认服务进程退出后 is_running 感知并复位外部锁存
        mgr._ext_probe_at = 0.0
        with patch.object(mgr, "_sakura_service_running", return_value=False):
            self.assertFalse(mgr.is_running())
            self.assertFalse(mgr._external_running)

    def test_proc_liveness_reflects_poll(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        mgr = FrpManager(cfg)
        proc = MagicMock()
        proc.poll.return_value = None
        mgr._proc = proc
        self.assertTrue(mgr.is_running())
        proc.poll.return_value = 0
        self.assertFalse(mgr.is_running())

    def test_start_wakes_early_on_healthy_output(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_frpc = os.path.join(tmp.name, "frpc.exe")
        with open(fake_frpc, "w", encoding="utf-8") as fh:
            fh.write("")

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = "tok-ready"
        cfg["host"]["frp"]["tunnel_ids"] = "12345"
        cfg["host"]["frp"]["frpc_path"] = fake_frpc
        mgr = FrpManager(cfg)

        pipe = _BlockingPipe()
        self.addCleanup(pipe.close)
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdout = pipe

        def _fake_popen(*_args: object, **_kwargs: object) -> MagicMock:
            pipe.push("2026/01/01 [I] [proxy] start proxy success\n")
            return proc

        t0 = time.monotonic()
        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.subprocess.Popen", side_effect=_fake_popen),
        ):
            ok, msg = mgr.start()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertTrue(ok)
        self.assertIn("12345", msg)
        self.assertLess(elapsed_ms, 200.0)

    def test_start_wakes_early_on_immediate_exit(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_frpc = os.path.join(tmp.name, "frpc.exe")
        with open(fake_frpc, "w", encoding="utf-8") as fh:
            fh.write("")

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = "tok-bad"
        cfg["host"]["frp"]["tunnel_ids"] = "99999"
        cfg["host"]["frp"]["frpc_path"] = fake_frpc
        mgr = FrpManager(cfg)

        proc = MagicMock()
        proc.poll.return_value = 1
        proc.returncode = 1
        proc.stdout = io.StringIO("login to server failed: invalid token tok-bad\n")

        t0 = time.monotonic()
        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.subprocess.Popen", return_value=proc),
        ):
            ok, msg = mgr.start()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertFalse(ok)
        self.assertNotIn("tok-bad", msg)
        self.assertIn("invalid token", msg)
        self.assertLess(elapsed_ms, 200.0)

    def test_start_caps_wait_at_timeout_when_silent(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_frpc = os.path.join(tmp.name, "frpc.exe")
        with open(fake_frpc, "w", encoding="utf-8") as fh:
            fh.write("")

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = "tok-silent"
        cfg["host"]["frp"]["tunnel_ids"] = "54321"
        cfg["host"]["frp"]["frpc_path"] = fake_frpc
        mgr = FrpManager(cfg)

        pipe = _BlockingPipe()
        self.addCleanup(pipe.close)
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = subprocess.TimeoutExpired(cmd="frpc", timeout=1.0)
        proc.stdout = pipe

        t0 = time.monotonic()
        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.subprocess.Popen", return_value=proc),
        ):
            ok, _msg = mgr.start()
        elapsed = time.monotonic() - t0
        self.assertTrue(ok)
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 1.5)


if __name__ == "__main__":
    unittest.main()
