# -*- coding: utf-8 -*-
"""FrpManager 脱敏、Sakura 凭据校验与进程存活性复位测试。"""

import copy
import unittest
from unittest.mock import MagicMock, patch

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.frp import FrpManager, sanitize_secret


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


if __name__ == "__main__":
    unittest.main()
