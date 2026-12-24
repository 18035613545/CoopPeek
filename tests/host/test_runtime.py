# -*- coding: utf-8 -*-
"""HostRuntime 状态快照、合并广播、连接限额与采源热切换测试。"""

import copy
import socket
import threading
import unittest
from unittest.mock import patch

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.client import ClientInfo
from cooppeek.host.runtime import HostRuntime


class TestHostRuntime(unittest.TestCase):
    def _make_runtime(self) -> HostRuntime:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        return rt

    def test_acquire_and_release_conn_limit(self) -> None:
        rt = self._make_runtime()
        rt.max_clients = 2
        self.assertTrue(rt.acquire_conn())
        self.assertTrue(rt.acquire_conn())
        self.assertFalse(rt.acquire_conn())
        self.assertEqual(rt.conn_count(), 2)
        rt.release_conn()
        self.assertEqual(rt.conn_count(), 1)
        self.assertTrue(rt.acquire_conn())

    def test_acquire_pending_enforces_per_ip_and_global_limits(self) -> None:
        rt = self._make_runtime()
        rt.max_pending_auth = 4
        rt.max_pending_auth_per_ip = 2

        # 同一来源 IP（含 IPv4-mapped IPv6 形式）最多占 2 个未认证槽位
        self.assertTrue(rt.acquire_pending(("10.0.0.1", 5001)))
        self.assertTrue(rt.acquire_pending(("::ffff:10.0.0.1", 5002)))
        self.assertFalse(rt.acquire_pending(("10.0.0.1", 5003)))
        self.assertEqual(rt._pending_count, 2)
        self.assertEqual(rt._pending_by_ip.get("10.0.0.1"), 2)

        # 其他来源 IP 仍可正常占用剩余全局槽位，直到全局上限 4
        self.assertTrue(rt.acquire_pending(("10.0.0.2", 5004)))
        self.assertTrue(rt.acquire_pending(("10.0.0.2", 5005)))
        self.assertFalse(rt.acquire_pending(("10.0.0.3", 5006)))
        self.assertEqual(rt._pending_count, 4)

        # 释放后按 IP 计数清零并可再次申请
        rt.release_pending(("10.0.0.1", 5001))
        rt.release_pending(("::ffff:10.0.0.1", 5002))
        self.assertNotIn("10.0.0.1", rt._pending_by_ip)
        self.assertTrue(rt.acquire_pending(("10.0.0.1", 5007)))
        self.assertEqual(rt._pending_count, 3)

    def test_register_and_unregister_sharer_falls_back_watchers(self) -> None:
        rt = self._make_runtime()
        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        for s in (s1, c1, s2, c2):
            self.addCleanup(s.close)

        info1 = ClientInfo(("127.0.0.1", 5001), username="alice")
        info1.viewer_id = "viewer:1"
        info2 = ClientInfo(("127.0.0.1", 5002), username="bob")
        info2.viewer_id = "viewer:2"
        with rt.clients_lock:
            rt.clients[s1] = info1
            rt.clients[s2] = info2

        with (
            patch.object(info1, "send_ctrl", return_value=None),
            patch.object(info2, "send_ctrl", return_value=None),
        ):
            sid = rt.register_sharer(info1)
            self.assertTrue(sid.startswith("peer:"))
            info2.watch_source = sid
            info2.need_key = False

            with rt.clients_lock:
                members = rt.build_members_locked()
            by_id = {m.id: m for m in members}
            self.assertIn(sid, by_id)
            self.assertTrue(by_id[sid].sharing)
            self.assertIn("viewer:2", by_id)

            # 下线共享者后，观看者立刻自动切回 local 并要求关键帧
            self.assertTrue(rt.unregister_sharer(info1))
            self.assertEqual(info2.watch_source, "local")
            self.assertTrue(info2.need_key)

    def test_broadcast_room_state_coalesces_concurrent_calls(self) -> None:
        rt = self._make_runtime()
        s1, c1 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(c1.close)
        info1 = ClientInfo(("127.0.0.1", 5003), username="charlie")
        info1.viewer_id = "viewer:3"
        with rt.clients_lock:
            rt.clients[s1] = info1

        sent: list[dict] = []

        def _fake_ctrl(_sock: socket.socket, obj: dict, send_timeout: float = 2.0) -> None:
            sent.append(obj)

        with patch.object(info1, "send_ctrl", side_effect=_fake_ctrl):
            threads = [threading.Thread(target=rt.broadcast_room_state) for _ in range(8)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=2.0)

        self.assertGreaterEqual(len(sent), 1)
        self.assertEqual(sent[-1]["action"], "room_state")
        self.assertEqual(sent[-1]["self_id"], "viewer:3")

    def test_update_capture_allows_explicit_none_region_reset(self) -> None:
        rt = self._make_runtime()
        region = {"left": 10, "top": 20, "width": 640, "height": 480}
        with patch("cooppeek.host.runtime.save_config", return_value=True):
            rt.update_capture(region=region)
            self.assertEqual(rt.slot["region"], region)
            rt.update_capture(region=None)
            self.assertIsNone(rt.slot["region"])

    def test_snapshot_contains_expected_keys(self) -> None:
        rt = self._make_runtime()
        snap = rt.get_snapshot()
        self.assertIn("clients", snap)
        self.assertIn("perf", snap)
        self.assertIn("bitrate_kbps", snap["perf"])
        self.assertIn("codec_name", snap["perf"])
        self.assertIn("net_status", snap)


if __name__ == "__main__":
    unittest.main()
