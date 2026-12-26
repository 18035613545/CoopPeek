# -*- coding: utf-8 -*-
"""FrpManager 脱敏、Sakura 凭据校验与进程存活性复位测试。"""

import copy
import io
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from cooppeek.core.config import save_config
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
        self.assertIn("访问密钥", msg)
        self.assertIn("隧道 ID", msg)
        self.assertNotIn("host.frp", msg)
        self.assertNotIn("tunnel_ids", msg)

    def test_missing_frpc_executable_returns_plain_guidance(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = "tok-missing-exe"
        cfg["host"]["frp"]["tunnel_ids"] = "12345"
        cfg["host"]["frp"]["frpc_path"] = "/nonexistent/path/frpc.exe"
        mgr = FrpManager(cfg)
        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch.object(mgr, "_locate_frpc", return_value="/nonexistent/path/frpc.exe"),
        ):
            ok, msg = mgr.start()
        self.assertFalse(ok)
        self.assertIn("frpc.exe", msg)
        self.assertIn("浏览", msg)
        self.assertNotIn("host.frp", msg)
        self.assertNotIn("tok-missing-exe", msg)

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
        proc.poll.return_value = 0
        mgr.stop()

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
        self.assertNotIn("rc=", msg)
        self.assertIn("实时日志", msg)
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
        proc.poll.return_value = 0
        mgr.stop()

    def test_start_never_passes_token_in_argv_and_cleans_temp_config_on_stop(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_frpc = os.path.join(tmp.name, "frpc.exe")
        with open(fake_frpc, "w", encoding="utf-8") as fh:
            fh.write("")

        canary = "SUPER_SECRET_FRP_TOKEN_ARG_CHECK"
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = ""
        cfg["host"]["frp"]["token_enc"] = "DPAPI_CIPHERTEXT"
        cfg["host"]["frp"]["tunnel_ids"] = "10001,10002"
        cfg["host"]["frp"]["frpc_path"] = fake_frpc
        mgr = FrpManager(cfg)

        pipe = _BlockingPipe()
        self.addCleanup(pipe.close)
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdout = pipe
        captured_args: list[str] = []

        def _fake_popen(args: list[str], **_kwargs: object) -> MagicMock:
            captured_args.extend(args)
            pipe.push("start proxy success\n")
            return proc

        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.dpapi_decrypt", return_value=canary) as dec,
            patch("cooppeek.host.frp.subprocess.Popen", side_effect=_fake_popen),
        ):
            ok, _msg = mgr.start()

        self.assertTrue(ok)
        dec.assert_called_once_with("DPAPI_CIPHERTEXT")
        self.assertEqual(len(captured_args), 3)
        self.assertEqual(captured_args[0], fake_frpc)
        self.assertEqual(captured_args[1], "-c")
        self.assertTrue(all(canary not in arg for arg in captured_args))

        temp_cfg = captured_args[2]
        self.assertTrue(os.path.exists(temp_cfg))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(temp_cfg).st_mode), 0o600)
        with open(temp_cfg, encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("token = %s" % canary, content)
        self.assertIn("tunnels = 10001,10002", content)

        def _terminate() -> None:
            proc.poll.return_value = 0

        proc.terminate.side_effect = _terminate
        mgr.stop()
        self.assertFalse(os.path.exists(temp_cfg))

    def test_temp_config_cleaned_up_on_popen_error_and_immediate_exit(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_frpc = os.path.join(tmp.name, "frpc.exe")
        with open(fake_frpc, "w", encoding="utf-8") as fh:
            fh.write("")

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = "tok-fail-clean"
        cfg["host"]["frp"]["tunnel_ids"] = "77777"
        cfg["host"]["frp"]["frpc_path"] = fake_frpc
        mgr = FrpManager(cfg)

        # 1) Popen 抛异常时立即清理临时文件
        seen_paths: list[str] = []

        def _boom(args: list[str], **_kwargs: object) -> object:
            seen_paths.append(args[2])
            raise OSError("spawn failed")

        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.subprocess.Popen", side_effect=_boom),
        ):
            ok, _msg = mgr.start()
        self.assertFalse(ok)
        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(os.path.exists(seen_paths[0]))

        # 2) 子进程启动后秒退时清理临时文件
        proc = MagicMock()
        proc.poll.return_value = 1
        proc.returncode = 1
        proc.stdout = io.StringIO("error: unsupported flag\n")

        def _immediate_exit(args: list[str], **_kwargs: object) -> MagicMock:
            seen_paths.append(args[2])
            return proc

        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.subprocess.Popen", side_effect=_immediate_exit),
        ):
            ok, _msg = mgr.start()
        self.assertFalse(ok)
        self.assertEqual(len(seen_paths), 2)
        self.assertFalse(os.path.exists(seen_paths[1]))

    def test_start_fails_closed_when_acl_restriction_or_newline_fails(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake_frpc = os.path.join(tmp.name, "frpc.exe")
        with open(fake_frpc, "w", encoding="utf-8") as fh:
            fh.write("")

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = "tok-acl"
        cfg["host"]["frp"]["tunnel_ids"] = "12345"
        cfg["host"]["frp"]["frpc_path"] = fake_frpc
        mgr = FrpManager(cfg)

        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.restrict_file_to_current_user", return_value=False),
            patch("cooppeek.host.frp.subprocess.Popen") as mock_popen,
        ):
            ok, msg = mgr.start()
        self.assertFalse(ok)
        self.assertNotIn("tok-acl", msg)
        mock_popen.assert_not_called()

        cfg["host"]["frp"]["token"] = "tok\n[evil]"
        with (
            patch.object(mgr, "_sakura_service_running", return_value=False),
            patch("cooppeek.host.frp.subprocess.Popen") as mock_popen,
        ):
            ok, msg = mgr.start()
        self.assertFalse(ok)
        self.assertNotIn("[evil]", msg)
        mock_popen.assert_not_called()

    @unittest.skipIf(sys.platform != "linux", "仅在 Linux 通过 /proc/<pid>/cmdline 校验进程参数")
    def test_stub_executable_hides_token_from_config_and_proc_cmdline(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stub = os.path.join(tmp.name, "frpc_stub.py")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "print('start proxy success', flush=True)\n"
                "time.sleep(30)\n"
            )
        os.chmod(stub, 0o700)

        canary = "DUMMY_FRP_TOKEN_CANARY_98765"
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["frp"]["token"] = canary
        cfg["host"]["frp"]["tunnel_ids"] = "10001"
        cfg["host"]["frp"]["frpc_path"] = stub
        cfg_path = os.path.join(tmp.name, "config.json")

        saved = save_config(cfg, "host", path=cfg_path)
        self.assertTrue(saved)
        with open(cfg_path, encoding="utf-8") as fh:
            plaintext_in_config = canary in fh.read()
        self.assertFalse(plaintext_in_config)

        mgr = FrpManager(cfg)
        self.addCleanup(mgr.stop)
        ok, _ = mgr.start()
        self.assertTrue(ok)
        assert mgr._proc is not None
        temp_cfg = mgr._temp_config_path
        self.assertIsNotNone(temp_cfg)
        with open(f"/proc/{mgr._proc.pid}/cmdline", "rb") as fh:
            cmdline = fh.read().replace(b"\x00", b" ").decode()
        self.assertNotIn(canary, cmdline)
        mgr.stop()
        assert temp_cfg is not None
        self.assertFalse(os.path.exists(temp_cfg))


if __name__ == "__main__":
    unittest.main()
