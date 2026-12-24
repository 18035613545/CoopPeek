# -*- coding: utf-8 -*-
"""共享端 TCP 服务、v3.0 挑战-应答认证、多源路由与 ABR 测试。"""

import copy
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cooppeek.core.constants import DEFAULT_CONFIG, MAX_CTRL_PAYLOAD, MSG_CTRL, PROTOCOL_VERSION
from cooppeek.host.client import ClientInfo
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import (
    _accept_loop,
    _dispatch_ctrl,
    _perf_tick,
    bind_listener,
    detect_lan_ipv4,
    handle_client,
    is_loopback_addr,
    is_loopback_host,
    is_private_lan_addr,
    listen_target,
    rebind_listener,
    route_frame,
)
from cooppeek.media.pipeline import PipelineParams
from cooppeek.protocol.auth import AccountStore, b64d, b64e, challenge_mac, derive_dk
from cooppeek.protocol.framing import (
    client_handshake,
    pack_video,
    recv_msg,
    send_msg,
)
from cooppeek.protocol.messages import Act, QualityFeedback


class TestListenTarget(unittest.TestCase):
    def test_default_loopback_and_fail_closed_blank(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.assertEqual(listen_target(cfg), ("127.0.0.1", 5700, False))

        # listen_host 为空字符串或非字符串时 fail-closed 回到 127.0.0.1
        cfg["host"]["listen_host"] = "   "
        self.assertEqual(listen_target(cfg), ("127.0.0.1", 5700, False))

        cfg["host"]["listen_host"] = "0.0.0.0"
        self.assertEqual(listen_target(cfg), ("0.0.0.0", 5700, True))

    def test_out_of_range_port_falls_back_to_default_not_clamped(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["port"] = 99999
        self.assertEqual(listen_target(cfg), ("127.0.0.1", 5700, False))

    def test_bind_listener_on_free_port(self) -> None:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
        probe.close()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = free_port
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        servers = bind_listener(rt)
        self.assertIsNotNone(servers)
        assert servers is not None
        for srv in servers:
            self.addCleanup(srv.close)
        self.assertGreaterEqual(len(servers), 1)
        self.assertEqual(servers[0].getsockname()[1], free_port)

    def test_loopback_and_private_lan_addr_helpers(self) -> None:
        for addr in (
            "127.0.0.1:5700",
            "localhost:5700",
            "[::1]:5700",
            "0.0.0.0:5700",
            "[::]:5700",
            "[::ffff:127.0.0.1]:5700",
        ):
            with self.subTest(loopback=addr):
                self.assertTrue(is_loopback_addr(addr))
                self.assertFalse(is_private_lan_addr(addr))

        for addr in ("192.168.1.20:5700", "10.0.0.5:5700", "172.16.0.8:5700"):
            with self.subTest(lan=addr):
                self.assertFalse(is_loopback_addr(addr))
                self.assertTrue(is_private_lan_addr(addr))

        self.assertFalse(is_loopback_addr("frp.example.com:20001"))
        self.assertFalse(is_private_lan_addr("frp.example.com:20001"))
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertFalse(is_loopback_host("0.0.0.0"))

    def test_detect_lan_ipv4_returns_valid_non_loopback_or_none(self) -> None:
        class _FakeUdp:
            def connect(self, _addr: tuple[str, int]) -> None:
                return None

            def getsockname(self) -> tuple[str, int]:
                return ("192.168.50.12", 54321)

            def close(self) -> None:
                return None

        with patch("cooppeek.host.server.socket.socket", return_value=_FakeUdp()):
            self.assertEqual(detect_lan_ipv4(), "192.168.50.12")

    def test_live_rebind_switches_port_and_accept_loop_serves_new_listener(self) -> None:
        p1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        p1.bind(("127.0.0.1", 0))
        port1 = p1.getsockname()[1]

        p2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        p2.bind(("127.0.0.1", 0))
        port2 = p2.getsockname()[1]
        p1.close()
        p2.close()
        self.assertNotEqual(port1, port2)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = port1
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        servers = bind_listener(rt)
        self.assertIsNotNone(servers)
        assert servers is not None

        accepted: list[tuple[str, int]] = []

        def _capture_spawn(s: socket.socket, a: object, _rt: HostRuntime) -> None:
            if isinstance(a, tuple):
                accepted.append((str(a[0]), int(a[1])))
            s.close()
            _rt.release_pending(a)
            _rt.release_conn()

        accept_th = threading.Thread(
            target=_accept_loop, args=(servers, rt, _capture_spawn), daemon=True,
        )
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        with patch("cooppeek.host.server.save_config", return_value=True) as mock_save:
            ok, msg = rebind_listener(rt, "0.0.0.0", port2)
        self.assertTrue(ok, msg)
        mock_save.assert_called_once()
        self.assertEqual(rt.cfg["host"]["listen_host"], "0.0.0.0")
        self.assertEqual(rt.cfg["host"]["port"], port2)
        self.assertEqual(rt.bound_addr, "0.0.0.0")
        self.assertIsNone(rt.startup_error)
        self.assertTrue(accept_th.is_alive())

        # 旧端口不再监听，新端口可正常接通并由同一个 _accept_loop 处理
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port1), timeout=0.5).close()

        cli = socket.create_connection(("127.0.0.1", port2), timeout=2.0)
        self.addCleanup(cli.close)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not accepted:
            time.sleep(0.01)
        self.assertEqual(len(accepted), 1)

    def test_rebind_failure_restores_previous_listener_and_keeps_clients(self) -> None:
        p1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        p1.bind(("127.0.0.1", 0))
        port1 = p1.getsockname()[1]
        p1.close()

        # 占用另一个端口制造绑定冲突
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = port1
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        self.assertIsNotNone(bind_listener(rt))

        # 模拟一个已认证在线客户端，验证重绑失败时不会被断开
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        self.addCleanup(s_cli.close)
        info = ClientInfo(("127.0.0.1", 43210), "alice")
        with rt.clients_lock:
            rt.clients[s_srv] = info

        with patch("cooppeek.host.server.save_config", return_value=True) as mock_save:
            ok, msg = rebind_listener(rt, "127.0.0.1", busy_port)
        self.assertFalse(ok)
        self.assertIn("已恢复原监听", msg)
        mock_save.assert_not_called()
        self.assertEqual(rt.cfg["host"]["port"], port1)
        self.assertEqual(rt.bound_addr, "127.0.0.1")
        self.assertIsNone(rt.startup_error)
        self.assertEqual(len(rt._servers), 1 if not rt.listen_dual_loopback else 2)
        with rt.clients_lock:
            self.assertIn(s_srv, rt.clients)
        self.assertGreaterEqual(s_srv.fileno(), 0)


class TestServerAuthAndRouting(unittest.TestCase):
    def _start_single_handler(
        self,
        rt: HostRuntime,
    ) -> tuple[socket.socket, threading.Thread]:
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        self.addCleanup(s_cli.close)
        s_cli.settimeout(3.0)
        th = threading.Thread(
            target=handle_client,
            args=(s_srv, ("127.0.0.1", 40000), rt),
            daemon=True,
        )
        th.start()
        return s_cli, th

    def test_v3_challenge_response_register_and_login(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = True
        cfg["host"]["auth"]["allow_register"] = "bootstrap"
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        proto = list(PROTOCOL_VERSION)

        # 1) 首个账号通过 CHAL(register) -> REG_PROOF 引导注册
        cli1, th1 = self._start_single_handler(rt)
        client_handshake(cli1)
        send_msg(cli1, {"action": Act.CHAL.value, "mode": "register", "user": "captain", "proto": proto})
        chal1 = recv_msg(cli1)
        self.assertEqual(chal1["action"], Act.CHAL.value)
        nonce1 = b64d(chal1["nonce"])
        iters1 = int(chal1["iter"])
        salt_hex = os.urandom(16).hex()
        dk1 = derive_dk("pass1234", salt_hex, iters1)
        proof1 = challenge_mac(dk1, nonce1, "captain")
        send_msg(
            cli1,
            {
                "action": Act.REG_PROOF.value,
                "user": "captain",
                "salt": salt_hex,
                "dk": dk1.hex(),
                "proof": b64e(proof1),
                "proto": proto,
            },
        )
        res1 = recv_msg(cli1)
        self.assertEqual(res1["action"], Act.AUTH_RESULT.value)
        self.assertTrue(res1["ok"], res1)
        self.assertEqual(store.count(), 1)
        cli1.close()
        th1.join(timeout=2.0)

        # 2) bootstrap 模式下已有账号后，新账号无法注册
        cli2, th2 = self._start_single_handler(rt)
        client_handshake(cli2)
        send_msg(cli2, {"action": Act.CHAL.value, "mode": "register", "user": "intruder", "proto": proto})
        res2 = recv_msg(cli2)
        self.assertEqual(res2["action"], Act.AUTH_RESULT.value)
        self.assertFalse(res2["ok"])
        cli2.close()
        th2.join(timeout=2.0)

        # 3) 已注册账号通过 CHAL(login) -> AUTH_PROOF 正常登录并收到 room_state
        cli3, th3 = self._start_single_handler(rt)
        client_handshake(cli3)
        send_msg(cli3, {"action": Act.CHAL.value, "mode": "login", "user": "captain", "proto": proto})
        chal3 = recv_msg(cli3)
        self.assertEqual(chal3["action"], Act.CHAL.value)
        nonce3 = b64d(chal3["nonce"])
        dk3 = derive_dk("pass1234", chal3["salt"], int(chal3["iter"]))
        proof3 = challenge_mac(dk3, nonce3, "captain")
        send_msg(
            cli3,
            {
                "action": Act.AUTH_PROOF.value,
                "user": "captain",
                "proof": b64e(proof3),
                "proto": proto,
            },
        )
        res3 = recv_msg(cli3)
        self.assertEqual(res3["action"], Act.AUTH_RESULT.value)
        self.assertTrue(res3["ok"], res3)
        rs3 = recv_msg(cli3)
        self.assertEqual(rs3["action"], Act.ROOM_STATE.value)
        cli3.close()
        th3.join(timeout=2.0)

    def test_pre_auth_oversized_ctrl_frame_rejected_without_parsing(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        cli, th = self._start_single_handler(rt)
        client_handshake(cli)
        # 发送超过 MAX_CTRL_PAYLOAD 的控制帧头，服务端须在读取 body 前直接断开且不触发 json.loads
        cli.sendall(struct.pack(">BI", MSG_CTRL, MAX_CTRL_PAYLOAD + 1))
        self.assertEqual(cli.recv(16), b"")
        th.join(timeout=2.0)
        self.assertFalse(th.is_alive())
        self.assertEqual(rt._pending_count, 0)

    def test_post_probe_idle_socket_expires_on_per_message_deadline(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        # 即使配置中残留历史 240 秒总时限，单条认证消息时限仍须及时回收空闲连接
        cfg["host"]["auth"]["auth_timeout"] = 240
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        with patch("cooppeek.host.server._AUTH_MSG_TIMEOUT_S", 0.25):
            cli, th = self._start_single_handler(rt)
            client_handshake(cli)
            send_msg(cli, {"action": Act.PROBE.value, "proto": list(PROTOCOL_VERSION)})
            reply = recv_msg(cli)
            self.assertEqual(reply.get("msg"), "需要登录")
            t0 = time.monotonic()
            # 探测后保持静默，服务端应在短时限内主动关闭连接并释放 pending 槽位
            self.assertEqual(cli.recv(16), b"")
            elapsed = time.monotonic() - t0
            th.join(timeout=2.0)
            self.assertFalse(th.is_alive())
            self.assertLess(elapsed, 2.0)
            self.assertEqual(rt._pending_count, 0)

    def test_single_ip_idle_probes_cannot_block_other_ip_login(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        ok_reg, msg_reg = store.register("alice", "alice-pass")
        self.assertTrue(ok_reg, msg_reg)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        # 单个恶意来源 IP 尝试发起 8 个空闲 PROBE，仅前 2 个获得 pending 槽位
        idle_socks: list[socket.socket] = []
        threads: list[threading.Thread] = []
        for idx in range(rt.max_pending_auth):
            s_srv, s_cli = socket.socketpair()
            self.addCleanup(s_srv.close)
            self.addCleanup(s_cli.close)
            s_cli.settimeout(2.0)
            th = threading.Thread(
                target=handle_client,
                args=(s_srv, ("198.51.100.10", 50000 + idx), rt),
                daemon=True,
            )
            th.start()
            threads.append(th)
            idle_socks.append(s_cli)

        # 合法客户端从另一 IP 发起登录，必须能够正常通过认证
        legit_srv, legit_cli = socket.socketpair()
        self.addCleanup(legit_srv.close)
        self.addCleanup(legit_cli.close)
        legit_cli.settimeout(3.0)
        legit_th = threading.Thread(
            target=handle_client,
            args=(legit_srv, ("203.0.113.20", 41000), rt),
            daemon=True,
        )
        legit_th.start()

        proto = list(PROTOCOL_VERSION)
        client_handshake(legit_cli)
        send_msg(legit_cli, {"action": Act.CHAL.value, "mode": "login", "user": "alice", "proto": proto})
        chal = recv_msg(legit_cli)
        self.assertEqual(chal["action"], Act.CHAL.value)
        dk = derive_dk("alice-pass", chal["salt"], int(chal["iter"]))
        proof = challenge_mac(dk, b64d(chal["nonce"]), "alice")
        send_msg(
            legit_cli,
            {"action": Act.AUTH_PROOF.value, "user": "alice", "proof": b64e(proof), "proto": proto},
        )
        res = recv_msg(legit_cli)
        self.assertTrue(res["ok"], res)
        legit_cli.close()
        legit_th.join(timeout=2.0)

        for s in idle_socks:
            s.close()
        for th in threads:
            th.join(timeout=2.0)
        self.assertEqual(rt._pending_count, 0)

    def test_watch_reject_and_share_request_to_viewer_id(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        for s in (s1, c1, s2, c2):
            self.addCleanup(s.close)

        info1 = ClientInfo(("127.0.0.1", 5101), username="alice")
        info1.viewer_id = "viewer:1"
        info2 = ClientInfo(("127.0.0.1", 5102), username="bob")
        info2.viewer_id = "viewer:2"
        with rt.clients_lock:
            rt.clients[s1] = info1
            rt.clients[s2] = info2

        sent1: list[dict] = []
        sent2: list[dict] = []
        with (
            patch.object(info1, "send_ctrl", side_effect=lambda _s, o, **_kw: sent1.append(o)),
            patch.object(info2, "send_ctrl", side_effect=lambda _s, o, **_kw: sent2.append(o)),
        ):
            # 1) 观看不存在的源触发 WATCH_REJECT
            _dispatch_ctrl(s1, info1, rt, {"action": Act.WATCH.value, "source": "peer:999"}, info1.addr, {})
            self.assertTrue(any(m.get("action") == Act.WATCH_REJECT.value for m in sent1))

            # 2) v3.0：对尚未共享的 viewer:2 发送 SHARE_REQUEST 应送达 SHARE_INVITE
            _dispatch_ctrl(s1, info1, rt, {"action": Act.SHARE_REQUEST.value, "target": "viewer:2"}, info1.addr, {})
            invites = [m for m in sent2 if m.get("action") == Act.SHARE_INVITE.value]
            self.assertEqual(len(invites), 1)
            self.assertEqual(invites[0]["from"], "alice")

    def test_zero_copy_route_frame_only_delivers_to_matching_subscribers(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        for s in (s1, c1, s2, c2):
            self.addCleanup(s.close)

        info1 = ClientInfo(("127.0.0.1", 5201))
        info1.watch_source = "peer:9"
        info1.sender_active = True
        info2 = ClientInfo(("127.0.0.1", 5202))
        info2.watch_source = "local"
        info2.sender_active = True
        with rt.clients_lock:
            rt.clients[s1] = info1
            rt.clients[s2] = info2

        raw = pack_video(b"nalu", keyframe=True, seq=1)
        delivered = route_frame(rt, "peer:9", raw, is_key=True)
        self.assertEqual(delivered, 1)
        self.assertEqual(info1.send_queue.qsize(), 1)
        self.assertEqual(info2.send_queue.qsize(), 0)

    def test_perf_tick_prefers_scale_down_when_decode_bound(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        cfg["host"]["perf"]["adaptive"] = True
        cfg["host"]["scale"] = 0.75
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        with rt.slot_lock:
            rt.slot["scale"] = 0.75
            rt.slot["bitrate"] = 2_000_000

        s1, c1 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(c1.close)
        info1 = ClientInfo(("127.0.0.1", 5301))
        info1.watch_source = "local"
        now = time.monotonic()
        info1.note_feedback(
            QualityFeedback(
                fps=20.0,
                src_fps=30.0,
                decode_ms=42.0,
                lat_ms=80.0,
                drop_pct=20.0,
                backlog_ms=400.0,
            ),
            now=now,
        )
        with rt.clients_lock:
            rt.clients[s1] = info1

        params = PipelineParams.from_config(cfg)
        scale_before = float(rt.slot["scale"])
        _perf_tick(rt, params)
        self.assertLess(float(rt.slot["scale"]), scale_before)


class TestAcceptLoopQuotas(unittest.TestCase):
    def _make_runtime_and_listener(
        self,
        *,
        max_clients: int = 4,
    ) -> tuple[HostRuntime, list[socket.socket], int]:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
        probe.close()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = free_port
        cfg["host"]["net"]["max_clients"] = max_clients
        cfg["host"]["net"]["msg_timeout_s"] = 5.0
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        servers = bind_listener(rt)
        self.assertIsNotNone(servers)
        assert servers is not None
        for srv in servers:
            self.addCleanup(srv.close)
        return rt, servers, free_port

    def _wait_until(self, predicate: object, timeout: float = 3.0) -> bool:
        assert callable(predicate)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    def test_over_quota_max_clients_spawns_zero_excess_threads(self) -> None:
        rt, servers, port = self._make_runtime_and_listener(max_clients=4)
        # 放宽单 IP 未认证上限以便在回环上专门验证全局 max_clients 配额
        rt.max_pending_auth_per_ip = 4
        accept_th = threading.Thread(
            target=_accept_loop,
            args=(servers, rt),
            name="host-accept-test",
            daemon=True,
        )
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        # 1) 占满 max_clients=4 个空闲 TCP 连接
        holders: list[socket.socket] = []
        for _ in range(4):
            c = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            holders.append(c)
            self.addCleanup(c.close)
        self.assertTrue(self._wait_until(lambda: rt.conn_count() == 4))

        # 2) 再发起 20 个超限原始 TCP 连接，验证零额外 client-handler 线程被创建
        orig_start = threading.Thread.start
        excess_threads_spawned = 0

        def _counting_start(th: threading.Thread) -> None:
            nonlocal excess_threads_spawned
            if th.name == "client-handler":
                excess_threads_spawned += 1
            orig_start(th)

        with patch.object(threading.Thread, "start", _counting_start):
            extras: list[socket.socket] = []
            for _ in range(20):
                s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                s.settimeout(2.0)
                extras.append(s)
            # 等待服务端同步关闭超限套接字（客户端读到 EOF 或连接重置）
            for s in extras:
                try:
                    data = s.recv(16)
                    self.assertEqual(data, b"")
                except ConnectionResetError:
                    pass
                finally:
                    s.close()

        self.assertEqual(excess_threads_spawned, 0)
        self.assertEqual(rt.conn_count(), 4)
        self.assertTrue(accept_th.is_alive())

        for c in holders:
            c.close()
        self.assertTrue(self._wait_until(lambda: rt.conn_count() == 0 and rt._pending_count == 0))

    def test_over_quota_pending_auth_releases_conn_without_spawning(self) -> None:
        rt, servers, port = self._make_runtime_and_listener(max_clients=8)
        rt.max_pending_auth = 2
        accept_th = threading.Thread(
            target=_accept_loop,
            args=(servers, rt),
            name="host-accept-test",
            daemon=True,
        )
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        holders: list[socket.socket] = []
        for _ in range(2):
            c = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            holders.append(c)
            self.addCleanup(c.close)
        self.assertTrue(self._wait_until(lambda: rt.conn_count() == 2 and rt._pending_count == 2))

        orig_start = threading.Thread.start
        excess_threads_spawned = 0

        def _counting_start(th: threading.Thread) -> None:
            nonlocal excess_threads_spawned
            if th.name == "client-handler":
                excess_threads_spawned += 1
            orig_start(th)

        with patch.object(threading.Thread, "start", _counting_start):
            for _ in range(5):
                s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                s.settimeout(2.0)
                try:
                    self.assertEqual(s.recv(16), b"")
                except ConnectionResetError:
                    pass
                finally:
                    s.close()

        # acquire_pending 失败时必须回退 release_conn，避免总连接槽位泄漏
        self.assertEqual(excess_threads_spawned, 0)
        self.assertEqual(rt.conn_count(), 2)
        self.assertEqual(rt._pending_count, 2)

        for c in holders:
            c.close()
        self.assertTrue(self._wait_until(lambda: rt.conn_count() == 0 and rt._pending_count == 0))

    def test_thread_start_runtime_error_keeps_accept_loop_alive_and_releases_quotas(self) -> None:
        rt, servers, port = self._make_runtime_and_listener(max_clients=4)
        accept_th = threading.Thread(
            target=_accept_loop,
            args=(servers, rt),
            name="host-accept-test",
            daemon=True,
        )
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        orig_start = threading.Thread.start
        injected = False

        def _fail_once(th: threading.Thread) -> None:
            nonlocal injected
            if th.name == "client-handler" and not injected:
                injected = True
                raise RuntimeError("can't start new thread")
            orig_start(th)

        with patch.object(threading.Thread, "start", _fail_once):
            s1 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            s1.settimeout(2.0)
            try:
                self.assertEqual(s1.recv(16), b"")
            except ConnectionResetError:
                pass
            finally:
                s1.close()

            self.assertTrue(injected)
            self.assertTrue(accept_th.is_alive())
            self.assertEqual(rt.conn_count(), 0)
            self.assertEqual(rt._pending_count, 0)

            # 异常恢复后，后续新连接仍能被正常接收
            s2 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            self.addCleanup(s2.close)
            self.assertTrue(self._wait_until(lambda: rt.conn_count() == 1))
            s2.close()
            self.assertTrue(self._wait_until(lambda: rt.conn_count() == 0 and rt._pending_count == 0))

    def test_custom_spawn_exception_releases_quotas_and_closes_socket(self) -> None:
        rt, servers, port = self._make_runtime_and_listener(max_clients=4)
        accepted_socks: list[socket.socket] = []

        def _failing_spawn(s: socket.socket, _a: object, _rt: HostRuntime) -> None:
            accepted_socks.append(s)
            raise ValueError("custom spawn boom")

        accept_th = threading.Thread(
            target=_accept_loop,
            args=(servers, rt, _failing_spawn),
            name="host-accept-test",
            daemon=True,
        )
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        s.settimeout(2.0)
        try:
            self.assertEqual(s.recv(16), b"")
        except ConnectionResetError:
            pass
        finally:
            s.close()

        self.assertTrue(self._wait_until(lambda: len(accepted_socks) == 1))
        self.assertTrue(accept_th.is_alive())
        self.assertEqual(rt.conn_count(), 0)
        self.assertEqual(rt._pending_count, 0)
        self.assertEqual(accepted_socks[0].fileno(), -1)


if __name__ == "__main__":
    unittest.main()
