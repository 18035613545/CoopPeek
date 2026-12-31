# -*- coding: utf-8 -*-
"""共享端 TCP 服务、v3.0 挑战-应答认证、多源路由与 ABR 测试。"""

import copy
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from collections import deque
from unittest.mock import patch

import numpy as np

from cooppeek.core.constants import (
    CODEC_H264,
    DEFAULT_CONFIG,
    MAX_CTRL_PAYLOAD,
    MSG_CTRL,
    MSG_VIDEO,
    PROTOCOL_VERSION,
    ROOM_MEMBER_NAME_MAX,
    VIDEO_FLAG_KEY,
)
from cooppeek.host.client import FEEDBACK_MIN_INTERVAL_S, ClientInfo, client_sender_loop
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import (
    _LOCAL_KEY_COOLDOWN_S,
    _accept_loop,
    _auth_required_phase,
    _capture_loop,
    _demand_tick,
    _dispatch_ctrl,
    _drop_encoder_bitrate,
    _encode_loop,
    _encode_static_keyframe,
    _forward_feedback_to_peer,
    _fps_from_window,
    _perf_tick,
    _request_local_keyframe,
    _send_auth_result,
    _send_loop,
    _worst_local_feedback,
    bind_listener,
    detect_lan_ipv4,
    detect_lan_ipv4_list,
    handle_client,
    is_loopback_addr,
    is_loopback_host,
    is_private_lan_addr,
    listen_target,
    normalize_connection_mode,
    rebind_listener,
    route_frame,
)
from cooppeek.media.pipeline import EncodedFrame, FrameEncoder, PipelineParams
from cooppeek.protocol.auth import AccountStore, b64d, b64e, challenge_mac, derive_dk
from cooppeek.protocol.framing import (
    client_handshake,
    pack_frame,
    pack_video,
    peek_video_header,
    recv_msg,
    send_msg,
)
from cooppeek.protocol.messages import Act, QualityFeedback
from cooppeek.protocol.tls import wrap_client_socket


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

    def test_detect_lan_ipv4_list_deduplicates_and_prioritizes_private_ips(self) -> None:
        class _FakeUdp:
            def connect(self, _addr: tuple[str, int]) -> None:
                return None

            def getsockname(self) -> tuple[str, int]:
                return ("192.168.50.12", 54321)

            def close(self) -> None:
                return None

        fake_infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.50.12", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.8", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("169.254.1.2", 0)),
        ]
        with (
            patch("cooppeek.host.server.socket.socket", return_value=_FakeUdp()),
            patch("cooppeek.host.server.socket.getaddrinfo", return_value=fake_infos),
        ):
            self.assertEqual(detect_lan_ipv4_list(), ["192.168.50.12", "10.0.0.8"])

    def test_normalize_connection_mode_explicit_and_inferred(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.assertEqual(normalize_connection_mode(cfg), "local")
        cfg["host"]["connection_mode"] = "frp"
        self.assertEqual(normalize_connection_mode(cfg), "frp")

        legacy = copy.deepcopy(DEFAULT_CONFIG)
        del legacy["host"]["connection_mode"]
        self.assertEqual(normalize_connection_mode(legacy), "local")
        legacy["host"]["listen_host"] = "0.0.0.0"
        self.assertEqual(normalize_connection_mode(legacy), "lan")
        legacy["host"]["listen_host"] = "127.0.0.1"
        legacy["host"]["frp"]["public_addr"] = "frp.example.com:20001"
        self.assertEqual(normalize_connection_mode(legacy), "frp")

    def test_rebind_listener_persists_connection_mode_and_preserves_on_failure(self) -> None:
        p1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        p1.bind(("127.0.0.1", 0))
        port1 = p1.getsockname()[1]
        p1.close()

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

        # 同端口 local -> frp 切换不报错且落盘 connection_mode
        with patch("cooppeek.host.server.save_config", return_value=True) as mock_save:
            ok, msg = rebind_listener(rt, "127.0.0.1", port1, connection_mode="frp")
        self.assertTrue(ok, msg)
        mock_save.assert_called_once()
        self.assertEqual(rt.cfg["host"]["connection_mode"], "frp")

        # 绑定冲突失败时保持原 connection_mode 与原监听
        with patch("cooppeek.host.server.save_config", return_value=True) as mock_save:
            ok, msg = rebind_listener(rt, "0.0.0.0", busy_port, connection_mode="lan")
        self.assertFalse(ok)
        mock_save.assert_not_called()
        self.assertEqual(rt.cfg["host"]["connection_mode"], "frp")
        self.assertEqual(rt.cfg["host"]["listen_host"], "127.0.0.1")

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
            target=_accept_loop,
            args=(servers, rt, _capture_spawn),
            daemon=True,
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
        initial_servers = len(rt._servers)
        self.assertIn(initial_servers, (1, 2))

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
        self.assertEqual(len(rt._servers), initial_servers)
        with rt.clients_lock:
            self.assertIn(s_srv, rt.clients)
        self.assertGreaterEqual(s_srv.fileno(), 0)

    def test_ip_helpers_handle_ipv4_mapped_zone_ids_and_loopback_names(self) -> None:
        self.assertTrue(is_loopback_host("[::ffff:127.0.0.1]"))
        self.assertFalse(is_loopback_host("::ffff:0.0.0.0"))
        self.assertTrue(is_loopback_addr("[::ffff:0.0.0.0]:5700"))
        self.assertFalse(is_private_lan_addr("[::ffff:0.0.0.0]:5700"))
        self.assertTrue(is_private_lan_addr("[::ffff:192.168.1.20]:5700"))
        self.assertFalse(is_loopback_addr("[::ffff:192.168.1.20]:5700"))
        self.assertFalse(is_private_lan_addr("[::ffff:8.8.8.8]:5700"))

        self.assertTrue(is_loopback_host("[::1%lo0]"))
        self.assertTrue(is_loopback_addr("[::1%lo0]:5700"))
        self.assertFalse(is_private_lan_addr("[::1%lo0]:5700"))
        self.assertTrue(is_private_lan_addr("[fe80::1%eth0]:5700"))
        self.assertFalse(is_loopback_addr("[fe80::1%eth0]:5700"))

        for host in ("", "   ", "localhost", "app.localhost"):
            with self.subTest(loopback_host=host):
                self.assertTrue(is_loopback_host(host))
        self.assertTrue(is_loopback_addr("app.localhost:5700"))

        with patch(
            "cooppeek.host.server._parse_host_ip",
            wraps=__import__("cooppeek.host.server", fromlist=["_parse_host_ip"])._parse_host_ip,
        ) as spy_parse:
            self.assertTrue(is_loopback_addr("0.0.0.0:5700"))
        self.assertEqual(spy_parse.call_count, 1)

    def test_rebind_listener_config_writes_both_branches_and_save_failure(self) -> None:
        p1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        p1.bind(("127.0.0.1", 0))
        port1 = p1.getsockname()[1]
        p2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        p2.bind(("127.0.0.1", 0))
        port2 = p2.getsockname()[1]
        p1.close()
        p2.close()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = port1
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        self.assertIsNotNone(bind_listener(rt))

        # 目标未变分支：写回配置并调用 save_config(..., "host")
        with patch("cooppeek.host.server.save_config", return_value=True) as mock_save:
            ok, msg = rebind_listener(rt, "127.0.0.1", port1, connection_mode="local")
        self.assertTrue(ok, msg)
        mock_save.assert_called_once_with(rt.cfg, "host")
        self.assertEqual(rt.cfg["host"]["listen_host"], "127.0.0.1")
        self.assertEqual(rt.cfg["host"]["port"], port1)
        self.assertEqual(rt.cfg["host"]["connection_mode"], "local")

        # 重绑分支落盘失败：仍切换监听并返回未落盘提示
        with patch("cooppeek.host.server.save_config", return_value=False) as mock_save:
            ok, msg = rebind_listener(rt, "127.0.0.1", port2, connection_mode="lan")
        self.assertTrue(ok, msg)
        self.assertIn("配置未落盘", msg)
        mock_save.assert_called_once_with(rt.cfg, "host")
        self.assertEqual(rt.cfg["host"]["port"], port2)
        self.assertEqual(rt.cfg["host"]["connection_mode"], "lan")


class TestServerAuthAndRouting(unittest.TestCase):
    def _start_single_handler(
        self,
        rt: HostRuntime,
        addr: tuple[str, int] = ("127.0.0.1", 40000),
    ) -> tuple[socket.socket, threading.Thread]:
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        s_cli.settimeout(3.0)
        th = threading.Thread(
            target=handle_client,
            args=(s_srv, addr, rt),
            daemon=True,
        )
        th.start()
        tls_cli, _fp = wrap_client_socket(s_cli, expected_fp=rt.get_cert_fingerprint(), timeout=3.0)
        self.addCleanup(tls_cli.close)
        tls_cli.settimeout(3.0)
        return tls_cli, th

    def _login_once(
        self,
        sock: socket.socket,
        user: str,
        password: str | None,
    ) -> dict:
        proto = list(PROTOCOL_VERSION)
        send_msg(sock, {"action": Act.CHAL.value, "mode": "login", "user": user, "proto": proto})
        chal = recv_msg(sock, deadline=time.monotonic() + 3.0)
        if chal.get("action") != Act.CHAL.value:
            return chal
        if password is None:
            proof = b"\x00" * 32
        else:
            dk = derive_dk(password, chal["salt"], int(chal["iter"]))
            proof = challenge_mac(dk, b64d(chal["nonce"]), user)
        send_msg(
            sock,
            {"action": Act.AUTH_PROOF.value, "user": user, "proof": b64e(proof), "proto": proto},
        )
        return recv_msg(sock, deadline=time.monotonic() + 3.0)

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
        send_msg(
            cli1, {"action": Act.CHAL.value, "mode": "register", "user": "captain", "proto": proto}
        )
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
        send_msg(
            cli2, {"action": Act.CHAL.value, "mode": "register", "user": "intruder", "proto": proto}
        )
        res2 = recv_msg(cli2)
        self.assertEqual(res2["action"], Act.AUTH_RESULT.value)
        self.assertFalse(res2["ok"])
        cli2.close()
        th2.join(timeout=2.0)

        # 3) 已注册账号通过 CHAL(login) -> AUTH_PROOF 正常登录并收到 room_state
        cli3, th3 = self._start_single_handler(rt)
        client_handshake(cli3)
        send_msg(
            cli3, {"action": Act.CHAL.value, "mode": "login", "user": "captain", "proto": proto}
        )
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
        legit_cli, _fp = wrap_client_socket(
            legit_cli,
            expected_fp=rt.get_cert_fingerprint(),
            timeout=3.0,
        )
        self.addCleanup(legit_cli.close)
        legit_cli.settimeout(3.0)

        proto = list(PROTOCOL_VERSION)
        client_handshake(legit_cli)
        send_msg(
            legit_cli, {"action": Act.CHAL.value, "mode": "login", "user": "alice", "proto": proto}
        )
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

    def test_login_succeeds_after_typos_and_resets_failure_counter(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        ok_reg, msg_reg = store.register("alice", "alice-pass")
        self.assertTrue(ok_reg, msg_reg)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        # 连续 2 次误输密码后第 3 次输入正确凭据应正常登录并重置失败计数
        cli1, th1 = self._start_single_handler(rt, ("127.0.0.1", 42001))
        client_handshake(cli1)
        for _ in range(2):
            res_bad = self._login_once(cli1, "alice", None)
            self.assertEqual(res_bad["action"], Act.AUTH_RESULT.value)
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["msg"], "用户名或密码错误")

        res_ok = self._login_once(cli1, "alice", "alice-pass")
        self.assertTrue(res_ok["ok"], res_ok)
        cli1.close()
        th1.join(timeout=2.0)

        # 登录成功后计数已清零，新连接再失败 4 次仍不会提前触发 5 次阈值锁定
        cli2, th2 = self._start_single_handler(rt, ("127.0.0.1", 42002))
        client_handshake(cli2)
        for _ in range(4):
            res_bad = self._login_once(cli2, "alice", None)
            self.assertEqual(res_bad["action"], Act.AUTH_RESULT.value)
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["msg"], "用户名或密码错误")
        cli2.close()
        th2.join(timeout=2.0)

    def test_login_lockout_across_connections_and_recovery_after_cooldown(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        self.assertTrue(store.register("alice", "alice-pass")[0])
        self.assertTrue(store.register("bob", "bob-pass")[0])

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        clock = [1000.0]
        with patch("cooppeek.host.runtime.time.monotonic", side_effect=lambda: clock[0]):
            # 连接 1 连续 4 次失败
            cli1, th1 = self._start_single_handler(rt, ("127.0.0.1", 43001))
            client_handshake(cli1)
            for _ in range(4):
                res = self._login_once(cli1, "alice", None)
                self.assertFalse(res["ok"])
                self.assertEqual(res["msg"], "用户名或密码错误")
            cli1.close()
            th1.join(timeout=2.0)

            # 连接 2 第 5 次失败触发冷却锁定，随后同一连接的 CHAL 被拒绝并关闭连接
            cli2, th2 = self._start_single_handler(rt, ("127.0.0.1", 43002))
            client_handshake(cli2)
            res5 = self._login_once(cli2, "alice", None)
            self.assertFalse(res5["ok"])
            self.assertEqual(res5["msg"], "用户名或密码错误")

            res6 = self._login_once(cli2, "alice", None)
            self.assertEqual(res6["action"], Act.AUTH_RESULT.value)
            self.assertFalse(res6["ok"])
            self.assertEqual(res6["msg"], "登录尝试过于频繁，请稍后再试")
            self.assertEqual(cli2.recv(16), b"")
            cli2.close()
            th2.join(timeout=2.0)

            # 新连接以 IPv4-mapped IPv6 地址尝试 alice 同样被拒绝
            cli3, th3 = self._start_single_handler(rt, ("::ffff:127.0.0.1", 43003))
            client_handshake(cli3)
            res7 = self._login_once(cli3, "alice", "alice-pass")
            self.assertEqual(res7["action"], Act.AUTH_RESULT.value)
            self.assertFalse(res7["ok"])
            self.assertEqual(res7["msg"], "登录尝试过于频繁，请稍后再试")
            self.assertEqual(cli3.recv(16), b"")
            cli3.close()
            th3.join(timeout=2.0)

            # 同回环地址（如 SakuraFrp 隧道）上的其他正常用户 bob 仍可登录
            cli_bob, th_bob = self._start_single_handler(rt, ("127.0.0.1", 43004))
            client_handshake(cli_bob)
            res_bob = self._login_once(cli_bob, "bob", "bob-pass")
            self.assertTrue(res_bob["ok"], res_bob)
            cli_bob.close()
            th_bob.join(timeout=2.0)

            # 冷却窗口（15s）过期后，alice 恢复正常登录
            clock[0] += 16.0
            cli4, th4 = self._start_single_handler(rt, ("127.0.0.1", 43005))
            client_handshake(cli4)
            res_ok = self._login_once(cli4, "alice", "alice-pass")
            self.assertTrue(res_ok["ok"], res_ok)
            cli4.close()
            th4.join(timeout=2.0)

    def test_auth_proof_blocked_when_lockout_triggered_after_challenge(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        self.assertTrue(store.register("alice", "alice-pass")[0])

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        proto = list(PROTOCOL_VERSION)
        cli, th = self._start_single_handler(rt, ("127.0.0.1", 44001))
        client_handshake(cli)
        # 在触发锁定前先拿到挑战
        send_msg(cli, {"action": Act.CHAL.value, "mode": "login", "user": "alice", "proto": proto})
        chal = recv_msg(cli, deadline=time.monotonic() + 3.0)
        self.assertEqual(chal["action"], Act.CHAL.value)

        # 另一并发路径触发锁定
        for _ in range(5):
            rt.auth_limiter.record_failure(("127.0.0.1", 44002), "alice")

        # 已持有挑战的 AUTH_PROOF 须在调用 verify_login_proof 前即被拒绝并关闭连接
        with patch.object(
            store, "verify_login_proof", wraps=store.verify_login_proof
        ) as spy_verify:
            send_msg(
                cli,
                {
                    "action": Act.AUTH_PROOF.value,
                    "user": "alice",
                    "proof": b64e(b"\x00" * 32),
                    "proto": proto,
                },
            )
            res = recv_msg(cli, deadline=time.monotonic() + 3.0)
            self.assertEqual(res["action"], Act.AUTH_RESULT.value)
            self.assertFalse(res["ok"])
            self.assertEqual(res["msg"], "登录尝试过于频繁，请稍后再试")
            self.assertEqual(cli.recv(16), b"")
            self.assertEqual(spy_verify.call_count, 0)
        cli.close()
        th.join(timeout=2.0)

    def _assert_peer_closed(self, sock: socket.socket) -> None:
        try:
            data = sock.recv(16)
        except OSError:
            return
        self.assertEqual(data, b"")

    def _register_once(
        self,
        sock: socket.socket,
        user: str,
        password: str | None = "pass1234",
        *,
        bad_proof: bool = False,
    ) -> dict:
        proto = list(PROTOCOL_VERSION)
        send_msg(sock, {"action": Act.CHAL.value, "mode": "register", "user": user, "proto": proto})
        chal = recv_msg(sock, deadline=time.monotonic() + 3.0)
        if chal.get("action") != Act.CHAL.value:
            return chal
        salt_hex = os.urandom(16).hex()
        dk_bytes = derive_dk(password or "pass1234", salt_hex, int(chal["iter"]))
        proof = b"\x00" * 32 if bad_proof else challenge_mac(dk_bytes, b64d(chal["nonce"]), user)
        send_msg(
            sock,
            {
                "action": Act.REG_PROOF.value,
                "user": user,
                "salt": salt_hex,
                "dk": dk_bytes.hex(),
                "proof": b64e(proof),
                "proto": proto,
            },
        )
        return recv_msg(sock, deadline=time.monotonic() + 3.0)

    def test_register_existing_user_collisions_trigger_lockout_and_recover(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        self.assertTrue(store.register("existing_probe", "legit-pass")[0])

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        cfg["host"]["auth"]["allow_register"] = "open"
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        clock = [2000.0]
        with patch("cooppeek.host.runtime.time.monotonic", side_effect=lambda: clock[0]):
            # 连续 5 次对已存在用户发起注册碰撞，第 5 次后触发 auth_limiter 锁定
            for idx in range(5):
                cli, th = self._start_single_handler(rt, ("127.0.0.1", 45000 + idx))
                client_handshake(cli)
                res = self._register_once(cli, "existing_probe", "probe-pass")
                self.assertEqual(res["action"], Act.AUTH_RESULT.value)
                self.assertFalse(res["ok"])
                self.assertEqual(res["msg"], "用户名已存在")
                cli.close()
                th.join(timeout=2.0)

            self.assertTrue(rt.auth_limiter.is_blocked(("127.0.0.1", 45010), "existing_probe"))

            # 第 6 次注册挑战在 CHAL 阶段即被限流拒绝并断开
            cli_blk, th_blk = self._start_single_handler(rt, ("127.0.0.1", 45011))
            client_handshake(cli_blk)
            res_blk = self._register_once(cli_blk, "existing_probe", "probe-pass")
            self.assertEqual(res_blk["action"], Act.AUTH_RESULT.value)
            self.assertFalse(res_blk["ok"])
            self.assertEqual(res_blk["msg"], "注册尝试过于频繁，请稍后再试")
            self._assert_peer_closed(cli_blk)
            cli_blk.close()
            th_blk.join(timeout=2.0)
            self.assertFalse(th_blk.is_alive())

            # 冷却窗口（15s）结束后，合法用户 existing_probe 仍可正常登录，不会被永久锁定
            clock[0] += 16.0
            cli_ok, th_ok = self._start_single_handler(rt, ("127.0.0.1", 45012))
            client_handshake(cli_ok)
            res_ok = self._login_once(cli_ok, "existing_probe", "legit-pass")
            self.assertTrue(res_ok["ok"], res_ok)
            cli_ok.close()
            th_ok.join(timeout=2.0)

    def test_register_invalid_proof_records_failure_and_blocks_post_challenge(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        cfg["host"]["auth"]["allow_register"] = "open"
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        proto = list(PROTOCOL_VERSION)
        # 持有挑战后，另一路径触发 auth_limiter 锁定，REG_PROOF 须在调用 register_derived 前被拒绝
        cli, th = self._start_single_handler(rt, ("127.0.0.1", 45100))
        client_handshake(cli)
        send_msg(
            cli, {"action": Act.CHAL.value, "mode": "register", "user": "target_u", "proto": proto}
        )
        chal = recv_msg(cli, deadline=time.monotonic() + 3.0)
        self.assertEqual(chal["action"], Act.CHAL.value)

        # 先通过 5 次非法 REG_PROOF 校验失败触发 target_u 锁定
        for idx in range(5):
            cli_bad, th_bad = self._start_single_handler(rt, ("198.51.100.9", 45110 + idx))
            client_handshake(cli_bad)
            res_bad = self._register_once(cli_bad, "target_u", bad_proof=True)
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["msg"], "注册挑战校验失败")
            cli_bad.close()
            th_bad.join(timeout=2.0)

        with patch.object(store, "register_derived", wraps=store.register_derived) as spy_register:
            salt_hex = os.urandom(16).hex()
            dk_bytes = derive_dk("pass1234", salt_hex, int(chal["iter"]))
            proof = challenge_mac(dk_bytes, b64d(chal["nonce"]), "target_u")
            send_msg(
                cli,
                {
                    "action": Act.REG_PROOF.value,
                    "user": "target_u",
                    "salt": salt_hex,
                    "dk": dk_bytes.hex(),
                    "proof": b64e(proof),
                    "proto": proto,
                },
            )
            res = recv_msg(cli, deadline=time.monotonic() + 3.0)
            self.assertEqual(res["action"], Act.AUTH_RESULT.value)
            self.assertFalse(res["ok"])
            self.assertEqual(res["msg"], "注册尝试过于频繁，请稍后再试")
            self._assert_peer_closed(cli)
            self.assertEqual(spy_register.call_count, 0)
        self.assertEqual(store.count(), 0)
        cli.close()
        th.join(timeout=2.0)
        self.assertFalse(th.is_alive())

    def test_rapid_sequential_registrations_from_single_ip_are_throttled(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        cfg["host"]["auth"]["allow_register"] = "open"
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        clock = [3000.0]
        with patch("cooppeek.host.runtime.time.monotonic", side_effect=lambda: clock[0]):
            limit = rt.reg_limiter.max_attempts
            for idx in range(limit):
                cli, th = self._start_single_handler(rt, ("127.0.0.1", 45200 + idx))
                client_handshake(cli)
                res = self._register_once(cli, f"probe_user_{idx:02d}", "pass1234")
                self.assertTrue(res["ok"], res)
                cli.close()
                th.join(timeout=2.0)
            self.assertEqual(store.count(), limit)

            # 超出单 IP 注册窗口上限后，后续注册被拒绝且不再写入 accounts.json
            with patch.object(
                store, "register_derived", wraps=store.register_derived
            ) as spy_register:
                cli_over, th_over = self._start_single_handler(rt, ("127.0.0.1", 45300))
                client_handshake(cli_over)
                res_over = self._register_once(cli_over, "probe_user_over", "pass1234")
                self.assertEqual(res_over["action"], Act.AUTH_RESULT.value)
                self.assertFalse(res_over["ok"])
                self.assertEqual(res_over["msg"], "注册尝试过于频繁，请稍后再试")
                self._assert_peer_closed(cli_over)
                self.assertEqual(spy_register.call_count, 0)
                cli_over.close()
                th_over.join(timeout=2.0)
                self.assertFalse(th_over.is_alive())
            self.assertEqual(store.count(), limit)

            # 另一来源 IP 仍可正常注册
            cli_other, th_other = self._start_single_handler(rt, ("203.0.113.50", 45301))
            client_handshake(cli_other)
            res_other = self._register_once(cli_other, "other_ip_user", "pass1234")
            self.assertTrue(res_other["ok"], res_other)
            cli_other.close()
            th_other.join(timeout=2.0)

            # 滑动窗口过期后，原 IP 恢复注册能力
            clock[0] += rt.reg_limiter.window_s + 1.0
            cli_rec, th_rec = self._start_single_handler(rt, ("127.0.0.1", 45302))
            client_handshake(cli_rec)
            res_rec = self._register_once(cli_rec, "recovered_user", "pass1234")
            self.assertTrue(res_rec["ok"], res_rec)
            cli_rec.close()
            th_rec.join(timeout=2.0)

    def test_register_rejected_when_account_cap_reached(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"), max_accounts=2)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        cfg["host"]["auth"]["allow_register"] = "open"
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        for idx in range(2):
            cli, th = self._start_single_handler(rt, (f"198.51.100.{idx + 1}", 45400 + idx))
            client_handshake(cli)
            res = self._register_once(cli, f"cap_user_{idx}", "pass1234")
            self.assertTrue(res["ok"], res)
            cli.close()
            th.join(timeout=2.0)

        cli_full, th_full = self._start_single_handler(rt, ("198.51.100.99", 45499))
        client_handshake(cli_full)
        res_full = self._register_once(cli_full, "cap_user_overflow", "pass1234")
        self.assertEqual(res_full["action"], Act.AUTH_RESULT.value)
        self.assertFalse(res_full["ok"])
        self.assertIn("上限", res_full["msg"])
        self.assertEqual(store.count(), 2)
        cli_full.close()
        th_full.join(timeout=2.0)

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
            _dispatch_ctrl(
                s1, info1, rt, {"action": Act.WATCH.value, "source": "peer:999"}, info1.addr, {}
            )
            self.assertTrue(any(m.get("action") == Act.WATCH_REJECT.value for m in sent1))

            # 2) v3.0：对尚未共享的 viewer:2 发送 SHARE_REQUEST 应送达 SHARE_INVITE
            _dispatch_ctrl(
                s1,
                info1,
                rt,
                {"action": Act.SHARE_REQUEST.value, "target": "viewer:2"},
                info1.addr,
                {},
            )
            invites = [m for m in sent2 if m.get("action") == Act.SHARE_INVITE.value]
            self.assertEqual(len(invites), 1)
            self.assertEqual(invites[0]["from"], "alice")

    def test_ping_sanitizes_invalid_timestamps_and_throttles_flood(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        s1, c1 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(c1.close)
        info = ClientInfo(("127.0.0.1", 5111), username="alice")
        sent: list[dict] = []
        clock = [5000.0]

        with (
            patch.object(info, "send_ctrl", side_effect=lambda _s, o, **_kw: sent.append(o)),
            patch("cooppeek.host.client.time.monotonic", side_effect=lambda: clock[0]),
        ):
            # 1) 合法正整数时间戳原样回显
            valid_ts = time.time_ns()
            _dispatch_ctrl(s1, info, rt, {"action": Act.PING.value, "t": valid_ts}, info.addr, {})
            self.assertEqual(sent[-1], {"action": Act.PONG.value, "t": valid_ts})

            # 2) 非法类型（bool/超长 str/大 list/dict/越界负数或超 64 位整数）统一回退为 0
            bad_values: list[object] = [
                True,
                False,
                "A" * 65536,
                [0] * 20000,
                {"k": "v" * 1024},
                -1,
                1 << 63,
                1.5,
            ]
            for idx, bad in enumerate(bad_values):
                clock[0] += 1.0
                _dispatch_ctrl(s1, info, rt, {"action": Act.PING.value, "t": bad}, info.addr, {})
                with self.subTest(idx=idx, bad_type=type(bad).__name__):
                    self.assertEqual(sent[-1], {"action": Act.PONG.value, "t": 0})
                    self.assertIs(type(sent[-1]["t"]), int)

            # 3) 同一时刻连续洪泛 30 条 PING，仅突发上限（5 条）获得 PONG，其余静默丢弃
            sent.clear()
            clock[0] += 10.0
            for idx in range(30):
                _dispatch_ctrl(
                    s1, info, rt, {"action": Act.PING.value, "t": idx + 1}, info.addr, {}
                )
            self.assertEqual(len(sent), 5)
            self.assertEqual([m["t"] for m in sent], [1, 2, 3, 4, 5])

            # 经过 0.5 秒补回 1 个令牌后恢复响应
            clock[0] += 0.5
            _dispatch_ctrl(s1, info, rt, {"action": Act.PING.value, "t": 999}, info.addr, {})
            self.assertEqual(len(sent), 6)
            self.assertEqual(sent[-1], {"action": Act.PONG.value, "t": 999})

    def test_watch_reject_bounds_source_and_rate_limits_throttled_flood(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        s1, c1 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(c1.close)
        info = ClientInfo(("127.0.0.1", 5112), username="alice")
        info.share_id = "peer:1"
        sent: list[dict] = []
        clock = [6000.0]

        with (
            patch.object(info, "send_ctrl", side_effect=lambda _s, o, **_kw: sent.append(o)),
            patch("cooppeek.host.client.time.monotonic", side_effect=lambda: clock[0]),
        ):
            # 1) 正常短 source 在 invalid / self / throttled 路径保留原字符串以支持客户端回滚
            _dispatch_ctrl(
                s1, info, rt, {"action": Act.WATCH.value, "source": "peer:999"}, info.addr, {}
            )
            self.assertEqual(
                sent[-1],
                {"action": Act.WATCH_REJECT.value, "source": "peer:999", "reason": "invalid"},
            )
            _dispatch_ctrl(
                s1, info, rt, {"action": Act.WATCH.value, "source": "peer:1"}, info.addr, {}
            )
            self.assertEqual(
                sent[-1],
                {"action": Act.WATCH_REJECT.value, "source": "peer:1", "reason": "self"},
            )
            # 超长字符串（> ROOM_MEMBER_NAME_MAX）在 invalid 路径置为 None，绝不原样回显
            _dispatch_ctrl(
                s1,
                info,
                rt,
                {"action": Act.WATCH.value, "source": "B" * (ROOM_MEMBER_NAME_MAX + 1)},
                info.addr,
                {},
            )
            self.assertEqual(
                sent[-1],
                {"action": Act.WATCH_REJECT.value, "source": None, "reason": "invalid"},
            )

            # 2) 第 4 次起进入 throttled 路径：dict 与超长字符串均置为 None，且被限流回包本身受令牌桶约束
            sent.clear()
            _dispatch_ctrl(
                s1,
                info,
                rt,
                {"action": Act.WATCH.value, "source": {"k": "C" * 65536}},
                info.addr,
                {},
            )
            _dispatch_ctrl(
                s1,
                info,
                rt,
                {"action": Act.WATCH.value, "source": "D" * 65536},
                info.addr,
                {},
            )
            # 继续连续洪泛 20 条 throttled WATCH，不应再产生额外 WATCH_REJECT 回包
            for _ in range(20):
                _dispatch_ctrl(
                    s1,
                    info,
                    rt,
                    {"action": Act.WATCH.value, "source": "peer:999"},
                    info.addr,
                    {},
                )
            self.assertEqual(len(sent), 2)
            self.assertEqual(
                sent,
                [
                    {"action": Act.WATCH_REJECT.value, "source": None, "reason": "throttled"},
                    {"action": Act.WATCH_REJECT.value, "source": None, "reason": "throttled"},
                ],
            )

            # 经过 2.0 秒补回 1 个回包令牌后，合法短 source 的 throttled 回包恢复并保留短 source
            clock[0] += 2.0
            _dispatch_ctrl(
                s1, info, rt, {"action": Act.WATCH.value, "source": "peer:42"}, info.addr, {}
            )
            self.assertEqual(len(sent), 3)
            self.assertEqual(
                sent[-1],
                {"action": Act.WATCH_REJECT.value, "source": "peer:42", "reason": "throttled"},
            )

    def test_authenticated_tcp_ping_and_watch_oversized_payloads_not_reflected(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        cli, th = self._start_single_handler(rt, ("127.0.0.1", 46001))
        client_handshake(cli)
        send_msg(cli, {"action": Act.PROBE.value, "proto": list(PROTOCOL_VERSION)})
        auth_res = recv_msg(cli, deadline=time.monotonic() + 3.0)
        self.assertTrue(auth_res.get("ok"), auth_res)
        # 消费认证后推送的首条 ROOM_STATE
        rs = recv_msg(cli, deadline=time.monotonic() + 3.0)
        self.assertEqual(rs.get("action"), Act.ROOM_STATE.value)

        def _send_compact_ctrl(sock: socket.socket, obj: dict[str, object]) -> None:
            raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            sock.sendall(struct.pack(">BI", MSG_CTRL, len(raw)) + raw)

        # 1) PING 带 60000 字节字符串和 20000 元素列表（均在 MAX_CTRL_PAYLOAD 内）不得回显
        _send_compact_ctrl(cli, {"action": Act.PING.value, "t": "A" * 60000})
        pong1 = recv_msg(cli, deadline=time.monotonic() + 3.0)
        self.assertEqual(pong1, {"action": Act.PONG.value, "t": 0})

        _send_compact_ctrl(cli, {"action": Act.PING.value, "t": [0] * 20000})
        pong2 = recv_msg(cli, deadline=time.monotonic() + 3.0)
        self.assertEqual(pong2, {"action": Act.PONG.value, "t": 0})

        # 2) 连续 3 次 WATCH 带 60000 字节字符串 -> invalid 且 source 为 None
        for _ in range(3):
            _send_compact_ctrl(cli, {"action": Act.WATCH.value, "source": "B" * 60000})
            rej = recv_msg(cli, deadline=time.monotonic() + 3.0)
            self.assertEqual(
                rej,
                {"action": Act.WATCH_REJECT.value, "source": None, "reason": "invalid"},
            )

        # 3) 第 4 次 WATCH 进入 throttled 且带大 dict -> throttled 且 source 为 None
        _send_compact_ctrl(cli, {"action": Act.WATCH.value, "source": {"k": "C" * 60000}})
        rej_throttled = recv_msg(cli, deadline=time.monotonic() + 3.0)
        self.assertEqual(
            rej_throttled,
            {"action": Act.WATCH_REJECT.value, "source": None, "reason": "throttled"},
        )

        cli.close()
        th.join(timeout=2.0)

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

    def test_route_frame_dispatches_peer_keyframe_async_when_sharer_stalled(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        sharer_s, sharer_c = socket.socketpair()
        slow_s, slow_c = socket.socketpair()
        healthy_pairs = [socket.socketpair() for _ in range(3)]
        for s in (sharer_s, sharer_c, slow_s, slow_c):
            self.addCleanup(s.close)
        for hs, hc in healthy_pairs:
            self.addCleanup(hs.close)
            self.addCleanup(hc.close)
        sharer_c.settimeout(3.0)

        sharer_info = ClientInfo(("127.0.0.1", 5210), username="sharer")
        sharer_info.sender_active = True

        slow_info = ClientInfo(("127.0.0.1", 5211), username="slow")
        slow_info.sender_active = True
        slow_info.need_key = False

        healthy_infos: list[ClientInfo] = []
        with rt.clients_lock:
            rt.clients[sharer_s] = sharer_info
            rt.clients[slow_s] = slow_info
            for idx, (hs, _hc) in enumerate(healthy_pairs):
                hi = ClientInfo(("127.0.0.1", 5220 + idx), username=f"healthy-{idx}")
                hi.sender_active = True
                hi.need_key = False
                rt.clients[hs] = hi
                healthy_infos.append(hi)

        # 注册共享者（屏蔽 room_state 广播干扰测试 socket 队列）
        with patch.object(rt, "broadcast_room_state", return_value=None):
            share_id = rt.register_sharer(sharer_info)
        slow_info.watch_source = share_id
        for hi in healthy_infos:
            hi.watch_source = share_id

        # 预填慢观众容量-1 发送队列，使下一次非关键帧路由触发丢帧并请求队友关键帧
        slow_info.enqueue_frame(pack_video(b"stale", keyframe=False, seq=1))

        # 模拟共享者控制写入暂时阻塞 0.25s，再放行真正写入 socket
        unblock_evt = threading.Event()
        send_entered = threading.Event()
        orig_send_ctrl = sharer_info.send_ctrl

        def _slow_send_ctrl(sock: socket.socket, obj: dict, send_timeout: float = 2.0) -> None:
            send_entered.set()
            unblock_evt.wait(timeout=2.0)
            orig_send_ctrl(sock, obj, send_timeout=send_timeout)

        sender_th = threading.Thread(
            target=client_sender_loop,
            args=(sharer_s, sharer_info, rt),
            daemon=True,
        )
        with patch.object(sharer_info, "send_ctrl", side_effect=_slow_send_ctrl):
            sender_th.start()
            try:
                delta = pack_video(b"delta", keyframe=False, seq=2)
                t0 = time.monotonic()
                delivered = route_frame(rt, share_id, delta, is_key=False)
                elapsed_ms = (time.monotonic() - t0) * 1000.0

                # route_frame 不得被共享者阻塞，须在 50ms 内返回并投递给全部健康观众
                self.assertEqual(delivered, 4)
                self.assertLess(elapsed_ms, 50.0)
                self.assertTrue(slow_info.need_key)
                self.assertEqual(slow_info.send_queue.get_nowait(), delta)
                for hi in healthy_infos:
                    self.assertEqual(hi.send_queue.qsize(), 1)
                    self.assertEqual(hi.send_queue.get_nowait(), delta)

                # 独立发送线程已异步进入 send_ctrl；放行后共享者对端应收到 REQ_KEYFRAME
                self.assertTrue(send_entered.wait(timeout=1.0))
                unblock_evt.set()
                msg = recv_msg(sharer_c, deadline=time.monotonic() + 2.0)
                self.assertEqual(msg.get("action"), Act.REQ_KEYFRAME.value)
            finally:
                unblock_evt.set()
                sharer_info.stop_sender()
                sender_th.join(timeout=2.0)

        # 验证彻底卡死（OSError）时仅淘汰该共享者，不影响其他健康观众存活
        sharer2_s, sharer2_c = socket.socketpair()
        self.addCleanup(sharer2_s.close)
        self.addCleanup(sharer2_c.close)
        sharer2_info = ClientInfo(("127.0.0.1", 5230), username="stalled-sharer")
        sharer2_info.sender_active = True
        with rt.clients_lock:
            rt.clients[sharer2_s] = sharer2_info
        with patch.object(rt, "broadcast_room_state", return_value=None):
            share_id2 = rt.register_sharer(sharer2_info)
        slow_info.watch_source = share_id2
        slow_info.need_key = False
        slow_info.enqueue_frame(pack_video(b"stale2", keyframe=False, seq=3))
        for hi in healthy_infos:
            hi.watch_source = share_id2
            hi.need_key = False

        sender2_th = threading.Thread(
            target=client_sender_loop,
            args=(sharer2_s, sharer2_info, rt),
            daemon=True,
        )
        with (
            patch.object(rt, "broadcast_room_state", return_value=None),
            patch.object(sharer2_info, "send_ctrl", side_effect=OSError("send timed out")),
        ):
            sender2_th.start()
            t1 = time.monotonic()
            route_frame(rt, share_id2, pack_video(b"delta2", keyframe=False, seq=4), is_key=False)
            self.assertLess((time.monotonic() - t1) * 1000.0, 50.0)
            sender2_th.join(timeout=2.0)

        self.assertFalse(sender2_th.is_alive())
        with rt.clients_lock:
            self.assertNotIn(sharer2_s, rt.clients)
            for hs, _hc in healthy_pairs:
                self.assertIn(hs, rt.clients)
        self.assertEqual(rt.get_sharer(share_id2), (None, None))
        for hi in healthy_infos:
            self.assertEqual(hi.watch_source, "local")

    def test_route_frame_coalesces_local_drops_through_request_local_keyframe(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        slow_pairs = [socket.socketpair() for _ in range(3)]
        healthy_pairs = [socket.socketpair() for _ in range(2)]
        for s, c in slow_pairs + healthy_pairs:
            self.addCleanup(s.close)
            self.addCleanup(c.close)

        slow_infos: list[ClientInfo] = []
        healthy_infos: list[ClientInfo] = []
        with rt.clients_lock:
            for idx, (ss, _sc) in enumerate(slow_pairs):
                si = ClientInfo(("127.0.0.1", 5300 + idx), username=f"slow-{idx}")
                si.watch_source = "local"
                si.sender_active = True
                si.need_key = False
                si.enqueue_frame(pack_video(b"stale", keyframe=False, seq=1))
                rt.clients[ss] = si
                slow_infos.append(si)
            for idx, (hs, _hc) in enumerate(healthy_pairs):
                hi = ClientInfo(("127.0.0.1", 5310 + idx), username=f"healthy-{idx}")
                hi.watch_source = "local"
                hi.sender_active = True
                hi.need_key = False
                rt.clients[hs] = hi
                healthy_infos.append(hi)

        rt.force_key = False
        rt.raw_evt.clear()
        clock = [100.0]

        clients_lock_held_in_req: list[bool] = []
        clients_lock_held_in_enqueue: list[bool] = []

        def _spy_request_local_keyframe(runtime: HostRuntime) -> bool:
            acquired = runtime.clients_lock.acquire(blocking=False)
            if acquired:
                runtime.clients_lock.release()
            clients_lock_held_in_req.append(not acquired)
            return _request_local_keyframe(runtime)

        orig_enqueue = slow_infos[0].enqueue_frame

        def _spy_enqueue(frame: bytes) -> bool:
            acquired = rt.clients_lock.acquire(blocking=False)
            if acquired:
                rt.clients_lock.release()
            clients_lock_held_in_enqueue.append(not acquired)
            return orig_enqueue(frame)

        with (
            patch("cooppeek.host.server.time.monotonic", side_effect=lambda: clock[0]),
            patch(
                "cooppeek.host.server._request_local_keyframe",
                side_effect=_spy_request_local_keyframe,
            ) as mock_req_key,
            patch.object(rt.raw_evt, "set", wraps=rt.raw_evt.set) as spy_raw_set,
            patch.object(slow_infos[0], "enqueue_frame", side_effect=_spy_enqueue),
        ):
            # 1) 三个慢观众在同一广播轮次同时丢帧：须合并为单次 _request_local_keyframe 调用
            delta1 = pack_video(b"delta-1", keyframe=False, seq=2)
            delivered = route_frame(rt, "local", delta1, is_key=False)
            self.assertEqual(delivered, 5)
            self.assertEqual(mock_req_key.call_count, 1)
            self.assertEqual(spy_raw_set.call_count, 1)
            self.assertTrue(rt.force_key)
            self.assertTrue(rt.raw_evt.is_set())
            self.assertEqual(clients_lock_held_in_req, [False])
            self.assertEqual(clients_lock_held_in_enqueue, [False])
            for si in slow_infos:
                self.assertTrue(si.need_key)
            for hi in healthy_infos:
                self.assertFalse(hi.need_key)
                self.assertEqual(hi.send_queue.get_nowait(), delta1)

            # 模拟编码线程消费掉本次 force_key
            with rt.slot_lock:
                rt.force_key = False
            rt.raw_evt.clear()

            # 2) 冷却期内后续非关键帧：已置 need_key 的慢观众应跳过投递
            clock[0] += 0.2
            delta2 = pack_video(b"delta-2", keyframe=False, seq=3)
            delivered2 = route_frame(rt, "local", delta2, is_key=False)
            self.assertEqual(delivered2, 2)
            self.assertEqual(mock_req_key.call_count, 1)
            self.assertEqual(spy_raw_set.call_count, 1)
            self.assertFalse(rt.force_key)
            for hi in healthy_infos:
                self.assertEqual(hi.send_queue.get_nowait(), delta2)

            # 3) 冷却期内又有新观众丢帧：走 _request_local_keyframe 但被 0.5s 冷却拦截，不唤醒编码器
            clock[0] += 0.1
            healthy_infos[0].enqueue_frame(pack_video(b"stale-h0", keyframe=False, seq=4))
            delta3 = pack_video(b"delta-3", keyframe=False, seq=5)
            delivered3 = route_frame(rt, "local", delta3, is_key=False)
            self.assertEqual(delivered3, 2)
            self.assertEqual(mock_req_key.call_count, 2)
            self.assertEqual(spy_raw_set.call_count, 1)
            self.assertFalse(rt.force_key)
            self.assertFalse(rt.raw_evt.is_set())
            self.assertTrue(healthy_infos[0].need_key)
            self.assertFalse(healthy_infos[1].need_key)
            self.assertEqual(healthy_infos[1].send_queue.get_nowait(), delta3)

            # 4) 超过 _LOCAL_KEY_COOLDOWN_S 后再发生丢帧：允许再次请求关键帧
            clock[0] += _LOCAL_KEY_COOLDOWN_S
            healthy_infos[1].enqueue_frame(pack_video(b"stale-h1", keyframe=False, seq=6))
            delta4 = pack_video(b"delta-4", keyframe=False, seq=7)
            delivered4 = route_frame(rt, "local", delta4, is_key=False)
            self.assertEqual(delivered4, 1)
            self.assertEqual(mock_req_key.call_count, 3)
            self.assertEqual(spy_raw_set.call_count, 2)
            self.assertTrue(rt.force_key)
            self.assertTrue(rt.raw_evt.is_set())
            self.assertTrue(healthy_infos[1].need_key)

            # 5) 关键帧到达后清除全部观众的 need_key，后续增量帧恢复投递
            for info in slow_infos + healthy_infos:
                while not info.send_queue.empty():
                    info.send_queue.get_nowait()
            key_pkt = pack_video(b"idr", keyframe=True, seq=8)
            self.assertEqual(route_frame(rt, "local", key_pkt, is_key=True), 5)
            for info in slow_infos + healthy_infos:
                self.assertFalse(info.need_key)
                self.assertEqual(info.send_queue.get_nowait(), key_pkt)
            delta5 = pack_video(b"delta-5", keyframe=False, seq=9)
            self.assertEqual(route_frame(rt, "local", delta5, is_key=False), 5)

    def test_route_frame_local_drop_semantics_unchanged_for_jpeg_and_keyframe(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        s, c = socket.socketpair()
        self.addCleanup(s.close)
        self.addCleanup(c.close)

        slow_info = ClientInfo(("127.0.0.1", 5320), username="slow-local")
        slow_info.watch_source = "local"
        slow_info.sender_active = True
        slow_info.need_key = False
        with rt.clients_lock:
            rt.clients[s] = slow_info

        rt.force_key = False
        rt.raw_evt.clear()
        with patch(
            "cooppeek.host.server._request_local_keyframe", wraps=_request_local_keyframe
        ) as mock_req_key:
            slow_info.enqueue_frame(pack_frame(b"old-jpeg", 1))
            jpeg_pkt = pack_frame(b"new-jpeg", 2)
            self.assertEqual(route_frame(rt, "local", jpeg_pkt, is_jpeg=True), 1)
            self.assertFalse(slow_info.need_key)
            self.assertEqual(mock_req_key.call_count, 0)
            self.assertFalse(rt.force_key)
            self.assertFalse(rt.raw_evt.is_set())

            key_pkt = pack_video(b"new-idr", keyframe=True, seq=3)
            self.assertEqual(route_frame(rt, "local", key_pkt, is_key=True), 1)
            self.assertFalse(slow_info.need_key)
            self.assertEqual(mock_req_key.call_count, 0)
            self.assertFalse(rt.force_key)
            self.assertFalse(rt.raw_evt.is_set())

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
            self.assertTrue(
                self._wait_until(lambda: rt.conn_count() == 0 and rt._pending_count == 0)
            )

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

    def test_handle_client_quota_rejection_logs_rolls_back_and_closes_socket(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["net"]["max_clients"] = 1
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        # 1) 总连接配额已满且 _pending_acquired=True：记录告警、回退 pending 并静默关闭套接字
        self.assertTrue(rt.acquire_conn())
        addr1 = ("198.51.100.1", 51001)
        self.assertTrue(rt.acquire_pending(addr1))
        s_srv1, s_cli1 = socket.socketpair()
        self.addCleanup(s_srv1.close)
        self.addCleanup(s_cli1.close)
        with self.assertLogs("cooppeek", level="WARNING") as cm1:
            handle_client(s_srv1, addr1, rt, _conn_acquired=False, _pending_acquired=True)
        self.assertTrue(any("连接数已达上限" in line for line in cm1.output))
        self.assertEqual(rt._pending_count, 0)
        self.assertEqual(rt.conn_count(), 1)
        self.assertEqual(s_srv1.fileno(), -1)
        rt.release_conn()

        # 2) 未认证连接配额已满：记录告警、回退总连接配额并静默关闭套接字
        rt.max_pending_auth = 1
        holder_addr = ("198.51.100.2", 51002)
        self.assertTrue(rt.acquire_pending(holder_addr))
        s_srv2, s_cli2 = socket.socketpair()
        self.addCleanup(s_srv2.close)
        self.addCleanup(s_cli2.close)
        with self.assertLogs("cooppeek", level="WARNING") as cm2:
            handle_client(s_srv2, ("198.51.100.3", 51003), rt)
        self.assertTrue(any("未认证连接数已达上限" in line for line in cm2.output))
        self.assertEqual(rt.conn_count(), 0)
        self.assertEqual(rt._pending_count, 1)
        self.assertEqual(s_srv2.fileno(), -1)
        rt.release_pending(holder_addr)

    def test_rapid_brute_force_across_six_tcp_connections_is_throttled(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        self.assertTrue(store.register("alice", "alice-pass")[0])

        rt, servers, port = self._make_runtime_and_listener(max_clients=8)
        rt.accounts = store
        accept_th = threading.Thread(
            target=_accept_loop,
            args=(servers, rt),
            name="host-accept-test",
            daemon=True,
        )
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        throttled_msgs: list[str] = []
        with patch.object(
            store, "verify_login_proof", wraps=store.verify_login_proof
        ) as spy_verify:
            for _conn_idx in range(6):
                raw_sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                sock: socket.socket = raw_sock
                try:
                    sock, _fp = wrap_client_socket(
                        raw_sock,
                        expected_fp=rt.get_cert_fingerprint(),
                        timeout=5.0,
                    )
                    client_handshake(sock, deadline=time.monotonic() + 5.0)
                    for _ in range(4):
                        send_msg(
                            sock,
                            {
                                "action": Act.CHAL.value,
                                "mode": "login",
                                "user": "alice",
                                "proto": list(PROTOCOL_VERSION),
                            },
                        )
                        chal = recv_msg(sock, deadline=time.monotonic() + 5.0)
                        if chal.get("action") != Act.CHAL.value:
                            self.assertEqual(chal.get("action"), Act.AUTH_RESULT.value)
                            self.assertFalse(chal.get("ok"))
                            throttled_msgs.append(str(chal.get("msg", "")))
                            break
                        send_msg(
                            sock,
                            {
                                "action": Act.AUTH_PROOF.value,
                                "user": "alice",
                                "proof": b64e(b"\x00" * 32),
                                "proto": list(PROTOCOL_VERSION),
                            },
                        )
                        res = recv_msg(sock, deadline=time.monotonic() + 5.0)
                        self.assertEqual(res.get("action"), Act.AUTH_RESULT.value)
                        self.assertFalse(res.get("ok"))
                finally:
                    sock.close()
                # 等待服务端回收当前短连接的 pending 槽位，避免触发并发连接配额而非登录限流
                self.assertTrue(self._wait_until(lambda: rt._pending_count == 0))

            # 24 次快速爆破尝试中，仅前 5 次到达 verify_login_proof，其余 5 轮连接均被限流拒绝
            self.assertEqual(spy_verify.call_count, 5)
            self.assertEqual(len(throttled_msgs), 5)
            self.assertTrue(all(m == "登录尝试过于频繁，请稍后再试" for m in throttled_msgs))


class _CountingCaptureSource:
    """用于验证按需采集门控的计数采集源，每帧递增像素以避免静止门控误拦截。"""

    def __init__(self) -> None:
        self.grabs = 0
        self._frame = np.zeros((64, 64, 3), dtype=np.uint8)

    def working(self) -> bool:
        return True

    def set_params(
        self,
        _backend: str,
        _monitor: int,
        _region: object,
        window_hwnd: int | None = None,
    ) -> bool:
        return True

    def grab(self) -> np.ndarray:
        self.grabs += 1
        self._frame[0, 0, 0] = self.grabs % 255
        return self._frame.copy()

    def close(self) -> None:
        pass


class TestLocalDemandGating(unittest.TestCase):
    def _wait_until(self, predicate: object, timeout: float = 2.0) -> bool:
        assert callable(predicate)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    def _drain_queue(self, info: ClientInfo) -> list[bytes]:
        items: list[bytes] = []
        while not info.send_queue.empty():
            try:
                items.append(info.send_queue.get_nowait())
            except Exception:
                break
        return items

    def _has_video_keyframe(self, packets: list[bytes]) -> bool:
        for pkt in packets:
            if len(pkt) < 5:
                continue
            kind, _plen = struct.unpack_from(">BI", pkt, 0)
            if kind != MSG_VIDEO:
                continue
            _ts, _codec, flags, _seq = peek_video_header(pkt[5:])
            if flags & VIDEO_FLAG_KEY:
                return True
        return False

    def test_local_media_loops_pause_when_idle_and_resume_with_keyframe(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["fps"] = 30
        cfg["host"]["auth"]["required"] = False
        cfg["host"]["perf"]["still"]["enabled"] = False
        src = _CountingCaptureSource()
        rt = HostRuntime(cfg, accounts=None, capture_factory=lambda _b, _m, _r: src)
        self.addCleanup(rt.shutdown)
        params = PipelineParams.from_config(cfg)

        encode_calls = 0
        force_key_calls = 0
        pack_calls = 0
        keyframes_total = 0

        def _fake_encode(
            _self: FrameEncoder,
            raw: np.ndarray,
            raw_ts: int,
            *,
            force_key: bool = False,
            scale: float = 1.0,
            quality: int = 80,
            fps: int | None = None,
            bitrate: int | None = None,
            target_width: int | None = None,
            encoder_sel: str | None = None,
        ) -> EncodedFrame:
            nonlocal encode_calls, force_key_calls, keyframes_total
            encode_calls += 1
            if force_key:
                force_key_calls += 1
                keyframes_total += 1
            return EncodedFrame(
                data=b"\x00\x00\x00\x01\x65idr" if force_key else b"\x00\x00\x00\x01\x41p",
                is_key=bool(force_key),
                is_video=True,
                ts=raw_ts,
                ms=1.0,
                frame=raw,
                w=int(raw.shape[1]),
                h=int(raw.shape[0]),
                codec_id=CODEC_H264,
                bitrate=1_000_000,
                keyframes=keyframes_total,
            )

        def _fake_force_idr(
            _self: FrameEncoder,
            frame: np.ndarray,
        ) -> tuple[tuple[bytes, bool, float, int], None]:
            nonlocal encode_calls, force_key_calls, keyframes_total
            encode_calls += 1
            force_key_calls += 1
            keyframes_total += 1
            return (b"\x00\x00\x00\x01\x65idr", True, 1.0, time.time_ns() // 1000), None

        orig_pack_video = pack_video

        def _counting_pack_video(*args: object, **kwargs: object) -> bytes:
            nonlocal pack_calls
            pack_calls += 1
            return orig_pack_video(*args, **kwargs)  # type: ignore[arg-type]

        with (
            patch.object(FrameEncoder, "encode", _fake_encode),
            patch.object(FrameEncoder, "force_idr", _fake_force_idr),
            patch("cooppeek.host.server.pack_video", _counting_pack_video),
        ):
            media_threads = [
                threading.Thread(
                    target=_capture_loop, args=(rt, params), name="test-cap", daemon=True
                ),
                threading.Thread(
                    target=_encode_loop, args=(rt, params), name="test-enc", daemon=True
                ),
                threading.Thread(target=_send_loop, args=(rt,), name="test-send", daemon=True),
            ]
            for th in media_threads:
                th.start()

            # 1) 0 个客户端时完全暂停：0 采集、0 编码、0 打包
            time.sleep(0.25)
            self.assertFalse(rt.local_demand_evt.is_set())
            self.assertEqual(src.grabs, 0)
            self.assertEqual(encode_calls, 0)
            self.assertEqual(pack_calls, 0)

            # 仅存在 peer:* 观看者时仍保持完全暂停
            sharer_s, sharer_c = socket.socketpair()
            viewer_s, viewer_c = socket.socketpair()
            for s in (sharer_s, sharer_c, viewer_s, viewer_c):
                self.addCleanup(s.close)

            sharer_info = ClientInfo(("127.0.0.1", 6101), username="sharer")
            sharer_info.viewer_id = "viewer:1"
            sharer_info.watch_source = "peer:2"
            sharer_info.sender_active = True

            viewer_info = ClientInfo(("127.0.0.1", 6102), username="viewer")
            viewer_info.viewer_id = "viewer:2"
            viewer_info.watch_source = "peer:1"
            viewer_info.sender_active = True

            with rt.clients_lock:
                rt.clients[sharer_s] = sharer_info
                rt.clients[viewer_s] = viewer_info
            with (
                patch.object(sharer_info, "send_ctrl", return_value=None),
                patch.object(viewer_info, "send_ctrl", return_value=None),
            ):
                share_id = rt.register_sharer(sharer_info)
                self.assertEqual(share_id, "peer:1")
                rt.sync_local_demand()
                time.sleep(0.25)
                self.assertFalse(rt.local_demand_evt.is_set())
                self.assertEqual(src.grabs, 0)
                self.assertEqual(encode_calls, 0)
                self.assertEqual(pack_calls, 0)

                # 2a) 新增 local 观看者立即唤醒流水线、置位 force_key 并投递关键帧
                local_s, local_c = socket.socketpair()
                self.addCleanup(local_s.close)
                self.addCleanup(local_c.close)
                local_info = ClientInfo(("127.0.0.1", 6103), username="local_viewer")
                local_info.viewer_id = "viewer:3"
                local_info.watch_source = "local"
                local_info.sender_active = True
                with rt.clients_lock:
                    rt.clients[local_s] = local_info
                with patch.object(local_info, "send_ctrl", return_value=None):
                    self.assertTrue(rt.sync_local_demand())
                    self.assertTrue(rt.local_demand_evt.is_set())
                    self.assertTrue(self._wait_until(lambda: not local_info.send_queue.empty()))
                    pkts = self._drain_queue(local_info)
                    self.assertTrue(self._has_video_keyframe(pkts))
                    self.assertGreaterEqual(force_key_calls, 1)
                    self.assertTrue(
                        self._wait_until(
                            lambda: (
                                rt.get_snapshot()["perf"]["capture_fps"] > 0.0
                                and rt.get_snapshot()["perf"]["encode_fps"] > 0.0
                                and rt.get_snapshot()["perf"]["send_fps"] > 0.0
                            )
                        )
                    )

                    # 3a) 通过 Act.WATCH 切走最后一个 local 观看者，流水线暂停且快照归零
                    _dispatch_ctrl(
                        local_s,
                        local_info,
                        rt,
                        {"action": Act.WATCH.value, "source": share_id},
                        local_info.addr,
                        {},
                    )
                    self.assertFalse(rt.local_demand_evt.is_set())
                    self.assertTrue(
                        self._wait_until(
                            lambda: (
                                rt.get_snapshot()["perf"]["capture_fps"] == 0.0
                                and rt.get_snapshot()["perf"]["encode_fps"] == 0.0
                                and rt.get_snapshot()["perf"]["send_fps"] == 0.0
                                and rt.get_snapshot()["perf"]["avg_send_ms"] == 0.0
                                and rt.get_snapshot()["perf"]["still"] is False
                            )
                        )
                    )
                    g0, e0, p0 = src.grabs, encode_calls, pack_calls
                    time.sleep(0.25)
                    self.assertEqual((src.grabs, encode_calls, pack_calls), (g0, e0, p0))

                    # 2b) 通过 Act.WATCH 切回 local 立即唤醒并投递关键帧
                    self._drain_queue(local_info)
                    fk_before = force_key_calls
                    _dispatch_ctrl(
                        local_s,
                        local_info,
                        rt,
                        {"action": Act.WATCH.value, "source": "local"},
                        local_info.addr,
                        {},
                    )
                    self.assertTrue(rt.local_demand_evt.is_set())
                    self.assertTrue(self._wait_until(lambda: not local_info.send_queue.empty()))
                    pkts_watch = self._drain_queue(local_info)
                    self.assertTrue(self._has_video_keyframe(pkts_watch))
                    self.assertGreater(force_key_calls, fk_before)

                    # 3b) 移除最后一个 local 观看者（drop_client），再次暂停并归零快照
                    self.assertTrue(rt.drop_client(local_s, "测试断开"))
                    self.assertFalse(rt.local_demand_evt.is_set())
                    self.assertTrue(
                        self._wait_until(
                            lambda: (
                                rt.get_snapshot()["perf"]["capture_fps"] == 0.0
                                and rt.get_snapshot()["perf"]["encode_fps"] == 0.0
                                and rt.get_snapshot()["perf"]["send_fps"] == 0.0
                            )
                        )
                    )
                    g1, e1, p1 = src.grabs, encode_calls, pack_calls
                    time.sleep(0.25)
                    self.assertEqual((src.grabs, encode_calls, pack_calls), (g1, e1, p1))

                    # 2c) unregister_sharer 将观看者回退到 local 时，立即唤醒并投递关键帧
                    self._drain_queue(viewer_info)
                    fk_before_unshare = force_key_calls
                    self.assertTrue(rt.unregister_sharer(sharer_info))
                    self.assertEqual(viewer_info.watch_source, "local")
                    self.assertTrue(rt.local_demand_evt.is_set())
                    self.assertTrue(self._wait_until(lambda: not viewer_info.send_queue.empty()))
                    pkts_fallback = self._drain_queue(viewer_info)
                    self.assertTrue(self._has_video_keyframe(pkts_fallback))
                    self.assertGreater(force_key_calls, fk_before_unshare)

                    # 清空客户端后经 _demand_tick 兜底收敛到暂停态
                    with rt.clients_lock:
                        rt.clients.clear()
                    _demand_tick(rt)
                    self.assertFalse(rt.local_demand_evt.is_set())
                    self.assertTrue(
                        self._wait_until(
                            lambda: (
                                rt.get_snapshot()["perf"]["capture_fps"] == 0.0
                                and rt.get_snapshot()["perf"]["encode_fps"] == 0.0
                                and rt.get_snapshot()["perf"]["send_fps"] == 0.0
                            )
                        )
                    )

            # 4) 暂停态下调用 shutdown()，全部媒体线程须在 1 秒内干净退出
            t_stop = time.monotonic()
            rt.shutdown()
            for th in media_threads:
                th.join(timeout=1.0)
                self.assertFalse(th.is_alive())
            self.assertLess(time.monotonic() - t_stop, 1.0)


class _DummyVideoEncoder:
    """记录 ABR set_bitrate 调用的轻量编码器桩。"""

    def __init__(self, initial_bps: int = 2_500_000) -> None:
        self.available = True
        self.bitrate = initial_bps
        self.calls: list[int] = []

    def set_bitrate(self, bps: int) -> bool:
        self.calls.append(bps)
        if bps == self.bitrate:
            return False
        self.bitrate = bps
        return True


class TestAbrFeedbackQuorumAndRateLimit(unittest.TestCase):
    def _make_runtime(self) -> HostRuntime:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        cfg["host"]["perf"]["adaptive"] = True
        cfg["host"]["fps"] = 30
        cfg["host"]["jpeg_quality"] = 80
        cfg["host"]["scale"] = 1.0
        cfg["host"]["codec"]["bitrate_kbps"] = 2500
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        with rt.slot_lock:
            rt.slot["scale"] = 1.0
            rt.slot["fps"] = 30
            rt.slot["quality"] = 80
            rt.slot["bitrate"] = 2_500_000
        return rt

    def _add_client(
        self,
        rt: HostRuntime,
        port: int,
        *,
        username: str,
        watch_source: str = "local",
    ) -> tuple[socket.socket, ClientInfo]:
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        self.addCleanup(s_cli.close)
        info = ClientInfo(("127.0.0.1", port), username=username)
        info.watch_source = watch_source
        with rt.clients_lock:
            rt.clients[s_srv] = info
        return s_srv, info

    def test_feedback_rate_limit_drops_excess_messages_in_dispatch_ctrl(self) -> None:
        rt = self._make_runtime()
        s1, info1 = self._add_client(rt, 7101, username="forger")

        clock = [1000.0]
        healthy_msg = {
            "action": Act.FEEDBACK.value,
            "fps": 30.0,
            "src_fps": 30.0,
            "backlog_ms": 10.0,
            "drop_pct": 0.0,
            "decode_ms": 5.0,
        }
        forged_msg = {
            "action": Act.FEEDBACK.value,
            "fps": 5.0,
            "src_fps": 60.0,
            "backlog_ms": 5000.0,
            "drop_pct": 50.0,
            "decode_ms": 200.0,
        }
        with patch("cooppeek.host.client.time.monotonic", side_effect=lambda: clock[0]):
            _dispatch_ctrl(s1, info1, rt, healthy_msg, info1.addr, {})
            fb1, _at1 = info1.latest_feedback()
            self.assertIsNotNone(fb1)
            assert fb1 is not None
            self.assertEqual(fb1.backlog_ms, 10.0)

            # 间隔不足 FEEDBACK_MIN_INTERVAL_S 时直接丢弃，不覆盖前一条反馈
            clock[0] += FEEDBACK_MIN_INTERVAL_S * 0.5
            _dispatch_ctrl(s1, info1, rt, forged_msg, info1.addr, {})
            fb2, _at2 = info1.latest_feedback()
            self.assertIsNotNone(fb2)
            assert fb2 is not None
            self.assertEqual(fb2.backlog_ms, 10.0)

            # 超过最小间隔后恢复受理
            clock[0] += FEEDBACK_MIN_INTERVAL_S
            _dispatch_ctrl(s1, info1, rt, forged_msg, info1.addr, {})
            fb3, _at3 = info1.latest_feedback()
            self.assertIsNotNone(fb3)
            assert fb3 is not None
            self.assertEqual(fb3.backlog_ms, 5000.0)

    def test_two_local_viewers_one_forged_stuck_does_not_degrade_shared_stream(self) -> None:
        rt = self._make_runtime()
        enc = _DummyVideoEncoder(2_500_000)
        with rt.codec_lock:
            rt.video_encoder = enc  # type: ignore[assignment]
            rt.target_bitrate = 2_500_000

        s_ok, info_ok = self._add_client(rt, 7201, username="healthy_viewer", watch_source="local")
        s_bad, info_bad = self._add_client(rt, 7202, username="forger_viewer", watch_source="local")

        healthy_fb = {
            "action": Act.FEEDBACK.value,
            "fps": 30.0,
            "src_fps": 30.0,
            "backlog_ms": 10.0,
            "drop_pct": 0.0,
            "decode_ms": 5.0,
        }
        forged_fb = {
            "action": Act.FEEDBACK.value,
            "fps": 5.0,
            "src_fps": 60.0,
            "backlog_ms": 5000.0,
            "drop_pct": 50.0,
            "decode_ms": 200.0,
        }
        _dispatch_ctrl(s_ok, info_ok, rt, healthy_fb, info_ok.addr, {})
        _dispatch_ctrl(s_bad, info_bad, rt, forged_fb, info_bad.addr, {})

        params = PipelineParams.from_config(rt.cfg)
        for _ in range(5):
            _perf_tick(rt, params)

        with rt.slot_lock:
            self.assertEqual(float(rt.slot["scale"]), 1.0)
            self.assertEqual(int(rt.slot["fps"]), 30)
            self.assertEqual(int(rt.slot["quality"]), 80)
            self.assertEqual(int(rt.slot["bitrate"]), 2_500_000)
        self.assertEqual(enc.calls, [])
        self.assertEqual(rt.target_bitrate, 2_500_000)

    def test_single_stuck_local_viewer_still_triggers_step_down(self) -> None:
        rt = self._make_runtime()
        enc = _DummyVideoEncoder(2_500_000)
        with rt.codec_lock:
            rt.video_encoder = enc  # type: ignore[assignment]
            rt.target_bitrate = 2_500_000

        s_only, info_only = self._add_client(rt, 7301, username="solo_viewer", watch_source="local")
        _dispatch_ctrl(
            s_only,
            info_only,
            rt,
            {
                "action": Act.FEEDBACK.value,
                "fps": 18.0,
                "src_fps": 30.0,
                "backlog_ms": 1500.0,
                "drop_pct": 15.0,
                "decode_ms": 6.0,
            },
            info_only.addr,
            {},
        )

        params = PipelineParams.from_config(rt.cfg)
        _perf_tick(rt, params)

        self.assertEqual(len(enc.calls), 1)
        self.assertLess(enc.bitrate, 2_500_000)
        self.assertLess(rt.target_bitrate, 2_500_000)

    def test_local_quorum_majority_stuck_and_decode_bound_median_resists_outlier(self) -> None:
        rt = self._make_runtime()
        enc = _DummyVideoEncoder(2_500_000)
        with rt.codec_lock:
            rt.video_encoder = enc  # type: ignore[assignment]
            rt.target_bitrate = 2_500_000

        _, v1 = self._add_client(rt, 7401, username="v1", watch_source="local")
        _, v2 = self._add_client(rt, 7402, username="v2", watch_source="local")
        _, v3 = self._add_client(rt, 7403, username="v3", watch_source="local")
        now = time.monotonic()
        # 2 名观众网络卡顿（非解码受限），1 名异常观众伪造超高 decode_ms：应降码率而非拉低全员分辨率
        v1.note_feedback(
            QualityFeedback(
                fps=20.0, src_fps=30.0, backlog_ms=1200.0, drop_pct=10.0, decode_ms=5.0
            ),
            now=now,
        )
        v2.note_feedback(
            QualityFeedback(
                fps=20.0, src_fps=30.0, backlog_ms=1400.0, drop_pct=12.0, decode_ms=6.0
            ),
            now=now,
        )
        v3.note_feedback(
            QualityFeedback(
                fps=5.0, src_fps=60.0, backlog_ms=5000.0, drop_pct=50.0, decode_ms=200.0
            ),
            now=now,
        )

        params = PipelineParams.from_config(rt.cfg)
        _perf_tick(rt, params)
        self.assertEqual(float(rt.slot["scale"]), 1.0)
        self.assertEqual(len(enc.calls), 1)
        self.assertLess(enc.bitrate, 2_500_000)

        # 当多数派（2/3）均报告解码受限时，才优先降低分辨率
        v2.note_feedback(
            QualityFeedback(
                fps=15.0, src_fps=30.0, backlog_ms=1400.0, drop_pct=12.0, decode_ms=45.0
            ),
            now=now,
        )
        _perf_tick(rt, params)
        self.assertLess(float(rt.slot["scale"]), 1.0)

    def test_watch_switch_and_unshare_clear_stale_feedback(self) -> None:
        rt = self._make_runtime()
        s_sharer, info_sharer = self._add_client(rt, 7501, username="sharer", watch_source="local")
        s_viewer, info_viewer = self._add_client(rt, 7502, username="viewer", watch_source="local")
        with patch.object(rt, "broadcast_room_state", return_value=None):
            share_id = rt.register_sharer(info_sharer)

        # 切换到 peer:1 并写入卡顿反馈
        _dispatch_ctrl(
            s_viewer,
            info_viewer,
            rt,
            {"action": Act.WATCH.value, "source": share_id},
            info_viewer.addr,
            {},
        )
        self.assertEqual(info_viewer.watch_source, share_id)
        info_viewer.note_feedback(
            QualityFeedback(
                fps=5.0, src_fps=30.0, backlog_ms=3000.0, drop_pct=30.0, decode_ms=10.0
            ),
            now=time.monotonic(),
        )
        self.assertIsNotNone(info_viewer.latest_feedback()[0])

        # 通过 Act.WATCH 切回 local 时必须清空旧源反馈，避免污染 local 仲裁
        _dispatch_ctrl(
            s_viewer,
            info_viewer,
            rt,
            {"action": Act.WATCH.value, "source": "local"},
            info_viewer.addr,
            {},
        )
        self.assertEqual(info_viewer.watch_source, "local")
        self.assertEqual(info_viewer.latest_feedback(), (None, 0.0))
        fb_local, count_local = _worst_local_feedback(rt)
        self.assertIsNone(fb_local)
        self.assertEqual(count_local, 0)

        # 共享者下线将观众自动切回 local 时，同样清空旧源反馈
        info_viewer.watch_source = share_id
        info_viewer.note_feedback(
            QualityFeedback(
                fps=5.0, src_fps=30.0, backlog_ms=3000.0, drop_pct=30.0, decode_ms=10.0
            ),
            now=time.monotonic(),
        )
        with patch.object(rt, "broadcast_room_state", return_value=None):
            self.assertTrue(rt.unregister_sharer(info_sharer))
        self.assertEqual(info_viewer.watch_source, "local")
        self.assertEqual(info_viewer.latest_feedback(), (None, 0.0))

    def test_peer_feedback_quorum_blocks_single_forger_and_throttles_forwarding(self) -> None:
        rt = self._make_runtime()
        _s_sharer, info_sharer = self._add_client(rt, 7601, username="sharer", watch_source="local")
        with patch.object(rt, "broadcast_room_state", return_value=None):
            share_id = rt.register_sharer(info_sharer)

        s_ok, info_ok = self._add_client(rt, 7602, username="healthy_viewer", watch_source=share_id)
        s_bad, info_bad = self._add_client(
            rt, 7603, username="forger_viewer", watch_source=share_id
        )

        sharer_ctrls: list[dict] = []
        clock = [2000.0]
        healthy_fb = {
            "action": Act.FEEDBACK.value,
            "fps": 30.0,
            "src_fps": 30.0,
            "backlog_ms": 10.0,
            "drop_pct": 0.0,
            "decode_ms": 5.0,
        }
        forged_fb = {
            "action": Act.FEEDBACK.value,
            "fps": 5.0,
            "src_fps": 60.0,
            "backlog_ms": 5000.0,
            "drop_pct": 50.0,
            "decode_ms": 200.0,
        }
        with (
            patch.object(
                info_sharer, "send_ctrl", side_effect=lambda _s, o, **_kw: sharer_ctrls.append(o)
            ),
            patch("cooppeek.host.client.time.monotonic", side_effect=lambda: clock[0]),
            patch("cooppeek.host.server.time.monotonic", side_effect=lambda: clock[0]),
        ):
            # 1) 2 名订阅者中仅 1 名伪造卡顿，不得向 peer:1 转发 FB_ADJUST
            _dispatch_ctrl(s_ok, info_ok, rt, healthy_fb, info_ok.addr, {})
            _dispatch_ctrl(s_bad, info_bad, rt, forged_fb, info_bad.addr, {})
            self.assertEqual(
                [m for m in sharer_ctrls if m.get("action") == Act.FB_ADJUST.value], []
            )

            # 2) 另一名订阅者也进入卡顿（2/2 多数派），立即允许转发 FB_ADJUST（未被前一次拒绝消耗冷却）
            clock[0] += 1.5
            _dispatch_ctrl(
                s_ok,
                info_ok,
                rt,
                {
                    "action": Act.FEEDBACK.value,
                    "fps": 12.0,
                    "src_fps": 30.0,
                    "backlog_ms": 1200.0,
                    "drop_pct": 12.0,
                    "decode_ms": 6.0,
                },
                info_ok.addr,
                {},
            )
            adjusts = [m for m in sharer_ctrls if m.get("action") == Act.FB_ADJUST.value]
            self.assertEqual(len(adjusts), 1)

            # 3) 冷却窗口内同一观众或另一观众再次上报均被限流，不会反复重置共享者恢复计时器
            clock[0] += 1.1
            _dispatch_ctrl(s_bad, info_bad, rt, forged_fb, info_bad.addr, {})
            self.assertEqual(
                len([m for m in sharer_ctrls if m.get("action") == Act.FB_ADJUST.value]), 1
            )

            # 4) 仅剩 1 名订阅者时，冷却过后正常允许转发（单人多数派 1/1）
            with rt.clients_lock:
                rt.clients.pop(s_ok, None)
            clock[0] += 3.0
            sent = _forward_feedback_to_peer(
                rt,
                share_id,
                QualityFeedback(backlog_ms=1500.0, drop_pct=15.0),
                info_bad.addr,
                sender=info_bad,
                now_mono=clock[0],
            )
            self.assertTrue(sent)
            self.assertEqual(
                len([m for m in sharer_ctrls if m.get("action") == Act.FB_ADJUST.value]), 2
            )


class TestServerInternalHelpers(unittest.TestCase):
    def test_send_auth_result_returns_status_and_handles_oserror(self) -> None:
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        self.addCleanup(s_cli.close)
        s_cli.settimeout(2.0)

        self.assertTrue(_send_auth_result(s_srv, True, "认证通过"))
        reply = recv_msg(s_cli, deadline=time.monotonic() + 2.0)
        self.assertEqual(reply["action"], Act.AUTH_RESULT.value)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["msg"], "认证通过")

        with patch("cooppeek.host.server.send_msg", side_effect=OSError("broken pipe")):
            self.assertFalse(_send_auth_result(s_srv, False, "发送失败"))

    def test_auth_required_phase_aborts_immediately_on_chal_reply_oserror(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = True
        cfg["host"]["auth"]["allow_register"] = "closed"
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        proto = list(PROTOCOL_VERSION)
        cases = [
            (
                "invalid_mode",
                {"action": Act.CHAL.value, "mode": "bad", "user": "a", "proto": proto},
            ),
            (
                "register_closed",
                {"action": Act.CHAL.value, "mode": "register", "user": "alice", "proto": proto},
            ),
        ]
        for label, chal_msg in cases:
            with self.subTest(case=label):
                s_srv, s_cli = socket.socketpair()
                self.addCleanup(s_srv.close)
                self.addCleanup(s_cli.close)
                with (
                    patch(
                        "cooppeek.host.server.recv_msg",
                        side_effect=[chal_msg, AssertionError("断线后不应继续读取下一条消息")],
                    ) as mock_recv,
                    patch("cooppeek.host.server.send_msg", side_effect=OSError("dead socket")),
                ):
                    ok, user = _auth_required_phase(
                        s_srv, ("127.0.0.1", 46001), rt, cfg["host"]["auth"]
                    )
                self.assertEqual((ok, user), (False, None))
                self.assertEqual(mock_recv.call_count, 1)

    def test_encode_static_keyframe_populates_slot_dimensions_for_video_and_jpeg(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        class _StubEncoder:
            codec_id = CODEC_H264
            bitrate = 1_500_000

        class _StubFrameEncoder:
            def __init__(self, encoder: object | None, res: object) -> None:
                self.encoder = encoder
                self._res = res

            def force_idr(self, _frame: np.ndarray) -> tuple[object, None]:
                return self._res, None

        # 1) 视频 IDR 路径须经 _store_encoded 写入 out_w / out_h 与 stats["encode_ms"]
        video_frame = np.zeros((360, 640, 3), dtype=np.uint8)
        with rt.slot_lock:
            rt.force_key = True
            rt.slot["out_w"] = 0
            rt.slot["out_h"] = 0
        rt.enc_evt.clear()
        fe_video = _StubFrameEncoder(
            _StubEncoder(), (b"\x00\x00\x00\x01\x65idr", True, 2.5, 123456)
        )
        _encode_static_keyframe(rt, fe_video, video_frame, 0.0)  # type: ignore[arg-type]
        self.assertTrue(rt.enc_evt.is_set())
        with rt.slot_lock:
            self.assertEqual(rt.slot["video"], b"\x00\x00\x00\x01\x65idr")
            self.assertEqual(rt.slot["video_ts"], 123456)
            self.assertTrue(rt.slot["is_key"])
            self.assertEqual(rt.slot["video_codec"], CODEC_H264)
            self.assertEqual(rt.slot["bitrate"], 1_500_000)
            self.assertEqual(rt.slot["encode_ms"], 2.5)
            self.assertEqual(rt.slot["out_w"], 640)
            self.assertEqual(rt.slot["out_h"], 360)
        with rt.stats_lock:
            self.assertEqual(rt.stats["encode_ms"], 2.5)

        # 2) JPEG 回退路径同样经 _store_encoded 写入 jpeg、bitrate=0 与 out_w / out_h
        jpeg_frame = np.zeros((240, 320, 3), dtype=np.uint8)
        with rt.slot_lock:
            rt.force_key = True
            rt.slot["out_w"] = 0
            rt.slot["out_h"] = 0
        rt.enc_evt.clear()
        fe_jpeg = _StubFrameEncoder(None, None)
        _encode_static_keyframe(rt, fe_jpeg, jpeg_frame, 0.0)  # type: ignore[arg-type]
        self.assertTrue(rt.enc_evt.is_set())
        with rt.slot_lock:
            self.assertIsInstance(rt.slot["jpeg"], bytes)
            self.assertGreater(len(rt.slot["jpeg"]), 0)
            self.assertEqual(rt.slot["bitrate"], 0)
            self.assertEqual(rt.slot["out_w"], 320)
            self.assertEqual(rt.slot["out_h"], 240)

    def test_fps_from_window_supports_float_and_tuple_windows(self) -> None:
        empty_win: deque[float] = deque()
        self.assertEqual(_fps_from_window(empty_win, 10.0), 0.0)

        single_win: deque[float] = deque([10.0])
        self.assertEqual(_fps_from_window(single_win, 10.0), 1.0)

        float_win: deque[float] = deque([9.5, 10.0, 10.5, 11.0])
        self.assertAlmostEqual(_fps_from_window(float_win, 11.0), 2.0, places=6)
        self.assertEqual(list(float_win), [10.0, 10.5, 11.0])

        zero_span: deque[float] = deque([10.0, 10.0])
        self.assertEqual(_fps_from_window(zero_span, 10.0), 2.0)

        tuple_win: deque[tuple[float, float]] = deque(
            [(9.2, 5.0), (10.0, 4.0), (10.5, 6.0), (11.0, 2.0)]
        )
        self.assertAlmostEqual(
            _fps_from_window(tuple_win, 11.0, lambda item: item[0]), 2.0, places=6
        )
        self.assertEqual(list(tuple_win), [(10.0, 4.0), (10.5, 6.0), (11.0, 2.0)])

    def test_drop_encoder_bitrate_and_both_perf_tick_video_branches(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        cfg["host"]["perf"]["adaptive"] = True
        cfg["host"]["fps"] = 30
        cfg["host"]["scale"] = 1.0
        cfg["host"]["codec"]["bitrate_kbps"] = 2000
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        params = PipelineParams.from_config(cfg)

        enc = _DummyVideoEncoder(2_000_000)
        with rt.codec_lock:
            rt.video_encoder = enc  # type: ignore[assignment]
            rt.target_bitrate = 2_000_000

        # 直接验证 _drop_encoder_bitrate：无出口上限按 0.7 系数降档，有出口上限取 0.9*egress
        self.assertTrue(_drop_encoder_bitrate(rt, 2_000_000, params.min_bitrate, 0.0))
        self.assertEqual(enc.calls[-1], 1_400_000)
        self.assertTrue(_drop_encoder_bitrate(rt, 1_400_000, params.min_bitrate, 1_000_000.0))
        self.assertEqual(enc.calls[-1], 900_000)
        self.assertFalse(_drop_encoder_bitrate(rt, params.min_bitrate, params.min_bitrate, 0.0))

        # 分支 1：video_mode 且 prefer_scale，在 scale 与 fps 均已触底时走码率降档兜底
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        self.addCleanup(s_cli.close)
        viewer = ClientInfo(("127.0.0.1", 7801), username="viewer")
        viewer.watch_source = "local"
        with rt.clients_lock:
            rt.clients[s_srv] = viewer

        enc.calls.clear()
        enc.bitrate = 2_000_000
        with rt.codec_lock:
            rt.target_bitrate = 2_000_000
        with rt.slot_lock:
            rt.slot["scale"] = params.scale_min
            rt.slot["fps"] = params.fps_min
            rt.slot["bitrate"] = 2_000_000
        viewer.note_feedback(
            QualityFeedback(
                fps=10.0, src_fps=30.0, backlog_ms=1500.0, drop_pct=15.0, decode_ms=45.0
            ),
            now=time.monotonic(),
        )
        _perf_tick(rt, params)
        self.assertEqual(enc.calls, [1_400_000])
        with rt.slot_lock:
            self.assertEqual(int(rt.slot["bitrate"]), 1_400_000)

        # 分支 2：video_mode 且非解码受限拥塞（prefer_scale=False），受出口带宽上限约束降码率
        enc.calls.clear()
        enc.bitrate = 2_000_000
        with rt.codec_lock:
            rt.target_bitrate = 2_000_000
        with rt.slot_lock:
            rt.slot["scale"] = 1.0
            rt.slot["fps"] = 30
            rt.slot["bitrate"] = 2_000_000
        viewer.note_feedback(
            QualityFeedback(
                fps=20.0, src_fps=30.0, backlog_ms=1500.0, drop_pct=15.0, decode_ms=5.0
            ),
            now=time.monotonic(),
        )
        with patch.object(viewer, "rate_kbps", return_value=125.0):
            _perf_tick(rt, params)
        expected_bps = int(125.0 * 8192.0 * 0.9)
        self.assertEqual(enc.calls, [expected_bps])
        with rt.slot_lock:
            self.assertEqual(float(rt.slot["scale"]), 1.0)
            self.assertEqual(int(rt.slot["bitrate"]), expected_bps)

    def test_standby_watch_pauses_local_and_peer_demand_and_ignores_keyframe(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        s_sharer, c_sharer = socket.socketpair()
        s_viewer, c_viewer = socket.socketpair()
        for s in (s_sharer, c_sharer, s_viewer, c_viewer):
            self.addCleanup(s.close)
        info_sharer = ClientInfo(("127.0.0.1", 7901), username="sharer")
        info_viewer = ClientInfo(("127.0.0.1", 7902), username="viewer")
        with rt.clients_lock:
            rt.clients[s_sharer] = info_sharer
            rt.clients[s_viewer] = info_viewer
        rt.sync_local_demand()
        self.assertTrue(rt.local_demand_evt.is_set())

        with patch.object(rt, "broadcast_room_state", return_value=None):
            share_id = rt.register_sharer(info_sharer)

        sharer_sent: list[dict[str, object]] = []
        viewer_sent: list[dict[str, object]] = []
        with (
            patch.object(
                info_sharer, "send_ctrl", side_effect=lambda _s, o, **_kw: sharer_sent.append(o)
            ),
            patch.object(
                info_viewer, "send_ctrl", side_effect=lambda _s, o, **_kw: viewer_sent.append(o)
            ),
        ):
            # 1) 两个客户端都切到 "none" 后，local_demand_evt 清零且 route_frame 不投递任何帧
            _dispatch_ctrl(
                s_sharer,
                info_sharer,
                rt,
                {"action": Act.WATCH.value, "source": "none"},
                info_sharer.addr,
                {},
            )
            self.assertEqual(info_sharer.watch_source, "none")
            self.assertTrue(rt.local_demand_evt.is_set())

            info_viewer.enqueue_frame(pack_video(b"\x00\x00\x00\x01\x65", keyframe=True, seq=1))
            _dispatch_ctrl(
                s_viewer,
                info_viewer,
                rt,
                {"action": Act.WATCH.value, "source": "none"},
                info_viewer.addr,
                {},
            )
            self.assertEqual(info_viewer.watch_source, "none")
            self.assertIsNone(info_viewer.consume_frame())
            self.assertFalse(rt.local_demand_evt.is_set())
            self.assertEqual(viewer_sent, [])

            delivered = route_frame(
                rt, "local", pack_video(b"\x00\x00\x00\x01\x65", keyframe=True, seq=2), is_key=True
            )
            self.assertEqual(delivered, 0)

            # 2) 待机态 REQ_KEYFRAME 与 FEEDBACK 均应忽略，不得唤醒编码器或写入反馈
            with rt.slot_lock:
                rt.force_key = False
            rt.raw_evt.clear()
            _dispatch_ctrl(
                s_viewer,
                info_viewer,
                rt,
                {"action": Act.REQ_KEYFRAME.value, "t": time.time_ns()},
                info_viewer.addr,
                {},
            )
            with rt.slot_lock:
                self.assertFalse(rt.force_key)
            self.assertFalse(rt.raw_evt.is_set())

            _dispatch_ctrl(
                s_viewer,
                info_viewer,
                rt,
                {"action": Act.FEEDBACK.value, "fps": 0.0, "backlog_ms": 2000.0},
                info_viewer.addr,
                {},
            )
            self.assertEqual(info_viewer.latest_feedback(), (None, 0.0))

            # 3) 观看队友流 -> 待机：_dispatch_ctrl 即时同步按需共享状态（SHARE_DEMAND True/False），且 _demand_tick 幂等
            sharer_sent.clear()
            _dispatch_ctrl(
                s_viewer,
                info_viewer,
                rt,
                {"action": Act.WATCH.value, "source": share_id},
                info_viewer.addr,
                {},
            )
            self.assertEqual(info_viewer.watch_source, share_id)
            self.assertIn({"action": Act.SHARE_DEMAND.value, "active": True}, sharer_sent)
            sharer_sent.clear()
            _demand_tick(rt)
            self.assertEqual(sharer_sent, [])

            sharer_sent.clear()
            _dispatch_ctrl(
                s_viewer,
                info_viewer,
                rt,
                {"action": Act.WATCH.value, "source": "none"},
                info_viewer.addr,
                {},
            )
            self.assertIn({"action": Act.SHARE_DEMAND.value, "active": False}, sharer_sent)
            sharer_sent.clear()
            _demand_tick(rt)
            self.assertEqual(sharer_sent, [])

            # 4) 快速来回切频道（none <-> local）连续 8 轮（16 次 WATCH）不应触发节流 WATCH_REJECT
            viewer_sent.clear()
            for _ in range(8):
                _dispatch_ctrl(
                    s_viewer,
                    info_viewer,
                    rt,
                    {"action": Act.WATCH.value, "source": "local"},
                    info_viewer.addr,
                    {},
                )
                self.assertEqual(info_viewer.watch_source, "local")
                self.assertTrue(rt.local_demand_evt.is_set())
                _dispatch_ctrl(
                    s_viewer,
                    info_viewer,
                    rt,
                    {"action": Act.WATCH.value, "source": "none"},
                    info_viewer.addr,
                    {},
                )
                self.assertEqual(info_viewer.watch_source, "none")
                self.assertFalse(rt.local_demand_evt.is_set())
            self.assertEqual(viewer_sent, [])


class TestPeerDemandSync(unittest.TestCase):
    """验证队友按需共享状态在切源、断开与取消共享时的即时同步、顺序、并发安全与低延迟。"""

    def _make_runtime(self) -> HostRuntime:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        return rt

    def _add_client(
        self,
        rt: HostRuntime,
        port: int,
        username: str,
        *,
        watch_source: str = "local",
        start_sender: bool = False,
    ) -> tuple[socket.socket, socket.socket, ClientInfo]:
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        self.addCleanup(s_cli.close)
        s_cli.settimeout(2.0)
        info = ClientInfo(("127.0.0.1", port), username=username)
        info.viewer_id = f"viewer:{port}"
        info.watch_source = watch_source
        with rt.clients_lock:
            rt.clients[s_srv] = info
        if start_sender:
            th = threading.Thread(
                target=client_sender_loop,
                args=(s_srv, info, rt),
                name=f"test-sender-{username}",
                daemon=True,
            )
            info.attach_sender_thread(th)
            th.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not info.sender_active:
                time.sleep(0.002)
            self.assertTrue(info.sender_active)
        return s_srv, s_cli, info

    def _recv_until_actions(
        self,
        sock: socket.socket,
        expected_actions: list[str],
        *,
        timeout: float = 1.0,
    ) -> list[dict[str, object]]:
        """持续读取控制消息直到按序收集完期望的 action（自动忽略夹杂的 ROOM_STATE）。"""
        matched: list[dict[str, object]] = []
        deadline = time.monotonic() + timeout
        while len(matched) < len(expected_actions) and time.monotonic() < deadline:
            msg = recv_msg(sock, deadline=deadline)
            if msg.get("action") == Act.ROOM_STATE.value:
                continue
            matched.append(msg)
        return matched

    def test_watch_dispatches_share_demand_before_req_keyframe_and_tick_is_idempotent(
        self,
    ) -> None:
        rt = self._make_runtime()
        _sharer_srv, sharer_cli, sharer_info = self._add_client(rt, 6201, "sharer")
        viewer_srv, _viewer_cli, viewer_info = self._add_client(rt, 6202, "viewer")

        share_id = rt.register_sharer(sharer_info)
        self.assertEqual(share_id, "peer:1")

        # 初始无观众订阅：首次同步下发 SHARE_DEMAND(active=False)
        self.assertEqual(rt.sync_peer_demand(), 1)
        init_msgs = self._recv_until_actions(sharer_cli, [Act.SHARE_DEMAND.value])
        self.assertEqual(init_msgs[0], {"action": Act.SHARE_DEMAND.value, "active": False})
        self.assertEqual(rt.sync_peer_demand(), 0)

        # 观众切到 peer:1：SHARE_DEMAND(active=True) 必须在 REQ_KEYFRAME 之前到达
        err = _dispatch_ctrl(
            viewer_srv,
            viewer_info,
            rt,
            {"action": Act.WATCH.value, "source": share_id},
            viewer_info.addr,
            {},
        )
        self.assertIsNone(err)
        wake_msgs = self._recv_until_actions(
            sharer_cli, [Act.SHARE_DEMAND.value, Act.REQ_KEYFRAME.value]
        )
        self.assertEqual(len(wake_msgs), 2)
        self.assertEqual(wake_msgs[0], {"action": Act.SHARE_DEMAND.value, "active": True})
        self.assertEqual(wake_msgs[1]["action"], Act.REQ_KEYFRAME.value)

        # _demand_tick 周期兜底保持幂等，不重复发送 SHARE_DEMAND
        _demand_tick(rt)
        sharer_cli.settimeout(0.05)
        with self.assertRaises(TimeoutError):
            recv_msg(sharer_cli, deadline=time.monotonic() + 0.05)
        sharer_cli.settimeout(2.0)

        # 最后一个观众切回 local：立即下发 SHARE_DEMAND(active=False)
        err = _dispatch_ctrl(
            viewer_srv,
            viewer_info,
            rt,
            {"action": Act.WATCH.value, "source": "local"},
            viewer_info.addr,
            {},
        )
        self.assertIsNone(err)
        pause_msgs = self._recv_until_actions(sharer_cli, [Act.SHARE_DEMAND.value])
        self.assertEqual(pause_msgs[0], {"action": Act.SHARE_DEMAND.value, "active": False})

        # 再次执行 _demand_tick 仍不重复发送
        _demand_tick(rt)
        sharer_cli.settimeout(0.05)
        with self.assertRaises(TimeoutError):
            recv_msg(sharer_cli, deadline=time.monotonic() + 0.05)

    def test_drop_client_and_unregister_sharer_sync_peer_demand_immediately(self) -> None:
        rt = self._make_runtime()
        sharer1_srv, sharer1_cli, sharer1_info = self._add_client(rt, 6211, "sharer1")
        _sharer2_srv, sharer2_cli, sharer2_info = self._add_client(rt, 6212, "sharer2")
        viewer_srv, _viewer_cli, viewer_info = self._add_client(rt, 6213, "viewer")

        sid1 = rt.register_sharer(sharer1_info)
        sid2 = rt.register_sharer(sharer2_info)

        # 1) 普通观众观看 peer:1，随后断开 -> peer:1 立即收到 SHARE_DEMAND(active=False)
        _dispatch_ctrl(
            viewer_srv,
            viewer_info,
            rt,
            {"action": Act.WATCH.value, "source": sid1},
            viewer_info.addr,
            {},
        )
        msgs1 = self._recv_until_actions(
            sharer1_cli, [Act.SHARE_DEMAND.value, Act.REQ_KEYFRAME.value]
        )
        self.assertEqual(msgs1[0], {"action": Act.SHARE_DEMAND.value, "active": True})
        self.assertEqual(
            self._recv_until_actions(sharer2_cli, [Act.SHARE_DEMAND.value])[0],
            {"action": Act.SHARE_DEMAND.value, "active": False},
        )

        self.assertTrue(rt.drop_client(viewer_srv, "测试断开"))
        self.assertEqual(
            self._recv_until_actions(sharer1_cli, [Act.SHARE_DEMAND.value])[0],
            {"action": Act.SHARE_DEMAND.value, "active": False},
        )

        # 2) sharer1 观看 peer:2，随后 sharer1 断开 -> peer:1 状态被清理且 peer:2 立即收到 active=False
        _dispatch_ctrl(
            sharer1_srv,
            sharer1_info,
            rt,
            {"action": Act.WATCH.value, "source": sid2},
            sharer1_info.addr,
            {},
        )
        msgs2 = self._recv_until_actions(
            sharer2_cli, [Act.SHARE_DEMAND.value, Act.REQ_KEYFRAME.value]
        )
        self.assertEqual(msgs2[0], {"action": Act.SHARE_DEMAND.value, "active": True})

        self.assertTrue(rt.drop_client(sharer1_srv, "共享者断开"))
        with rt._demand_lock:
            self.assertNotIn(sid1, rt._demand_state)
            self.assertIs(rt._demand_state.get(sid2), False)
        self.assertEqual(
            self._recv_until_actions(sharer2_cli, [Act.SHARE_DEMAND.value])[0],
            {"action": Act.SHARE_DEMAND.value, "active": False},
        )

        # 3) sharer2 主动取消共享（Act.UNSHARE）-> _demand_state 清理且不再残留
        self.assertTrue(rt.unregister_sharer(sharer2_info))
        with rt._demand_lock:
            self.assertNotIn(sid2, rt._demand_state)

    def test_sync_peer_demand_drops_broken_sharer_on_oserror_without_blocking_others(self) -> None:
        rt = self._make_runtime()
        broken_srv, _broken_cli, broken_info = self._add_client(rt, 6221, "broken")
        healthy_srv, healthy_cli, healthy_info = self._add_client(rt, 6222, "healthy")
        _v1_srv, _v1_cli, _v1_info = self._add_client(rt, 6223, "v1", watch_source="peer:1")
        _v2_srv, _v2_cli, _v2_info = self._add_client(rt, 6224, "v2", watch_source="peer:2")

        sid1 = rt.register_sharer(broken_info)
        sid2 = rt.register_sharer(healthy_info)
        self.assertEqual((sid1, sid2), ("peer:1", "peer:2"))

        with patch.object(broken_info, "send_ctrl", side_effect=OSError("broken pipe")):
            sent = rt.sync_peer_demand()

        self.assertEqual(sent, 1)
        with rt.clients_lock:
            self.assertNotIn(broken_srv, rt.clients)
            self.assertIn(healthy_srv, rt.clients)
        with rt._demand_lock:
            self.assertNotIn(sid1, rt._demand_state)
            self.assertIs(rt._demand_state.get(sid2), True)
        self.assertEqual(
            self._recv_until_actions(healthy_cli, [Act.SHARE_DEMAND.value])[0],
            {"action": Act.SHARE_DEMAND.value, "active": True},
        )

    def test_sync_peer_demand_concurrent_thread_safety(self) -> None:
        rt = self._make_runtime()
        sharer_pairs = [self._add_client(rt, 6230 + i, f"sharer{i}") for i in range(3)]
        viewer_pairs = [self._add_client(rt, 6240 + i, f"viewer{i}") for i in range(4)]

        share_ids = [rt.register_sharer(info) for _srv, _cli, info in sharer_pairs]
        for _srv, _cli, info in sharer_pairs + viewer_pairs:
            info.send_ctrl = lambda _s, _obj, _t=2.0: None  # type: ignore[method-assign]
            info.send_raw_sync = lambda _s, _f, _t=2.0: None  # type: ignore[method-assign]

        errors: list[BaseException] = []
        barrier = threading.Barrier(4)

        def _watch_worker(idx: int) -> None:
            try:
                barrier.wait(timeout=2.0)
                v_srv, _v_cli, v_info = viewer_pairs[idx]
                sources = ["local", *share_ids]
                for step in range(40):
                    target = sources[(step + idx) % len(sources)]
                    with rt.clients_lock:
                        v_info.watch_source = target
                    rt.sync_peer_demand()
                    if step % 10 == 0:
                        _demand_tick(rt)
                _ = v_srv
            except BaseException as exc:
                errors.append(exc)

        def _unshare_worker() -> None:
            try:
                barrier.wait(timeout=2.0)
                _srv, _cli, target_info = sharer_pairs[0]
                for _ in range(20):
                    rt.unregister_sharer(target_info)
                    rt.register_sharer(target_info)
                    rt.sync_peer_demand()
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=_watch_worker, args=(0,), daemon=True),
            threading.Thread(target=_watch_worker, args=(1,), daemon=True),
            threading.Thread(target=_watch_worker, args=(2,), daemon=True),
            threading.Thread(target=_unshare_worker, daemon=True),
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)
            self.assertFalse(th.is_alive(), "并发压测线程未按时结束，疑似死锁")

        self.assertEqual(errors, [])

        # 最终再收敛一次，核对 _demand_state 与当前在线观看者计数完全一致
        rt.sync_peer_demand()
        with rt.clients_lock:
            expected: dict[str, bool] = {}
            counts: dict[str, int] = {}
            for info in rt.clients.values():
                if info.watch_source:
                    counts[info.watch_source] = counts.get(info.watch_source, 0) + 1
            for info in rt.clients.values():
                if info.share_id:
                    expected[info.share_id] = counts.get(info.share_id, 0) > 0
        with rt._demand_lock:
            for sid, active in expected.items():
                self.assertEqual(rt._demand_state.get(sid), active)

    def test_peer_demand_switch_latency_under_50ms_with_async_sender(self) -> None:
        rt = self._make_runtime()
        _sharer_srv, sharer_cli, sharer_info = self._add_client(
            rt, 6251, "async-sharer", start_sender=True
        )
        viewer_srv, _viewer_cli, viewer_info = self._add_client(rt, 6252, "async-viewer")

        share_id = rt.register_sharer(sharer_info)
        rt.sync_peer_demand()
        self.assertEqual(
            self._recv_until_actions(sharer_cli, [Act.SHARE_DEMAND.value])[0],
            {"action": Act.SHARE_DEMAND.value, "active": False},
        )

        # 不启动 _room_state_loop，仅靠即时同步：0→1 唤醒延迟必须远小于 50 ms 且先于 REQ_KEYFRAME
        t0 = time.perf_counter()
        err = _dispatch_ctrl(
            viewer_srv,
            viewer_info,
            rt,
            {"action": Act.WATCH.value, "source": share_id},
            viewer_info.addr,
            {},
        )
        self.assertIsNone(err)
        wake_msgs = self._recv_until_actions(
            sharer_cli, [Act.SHARE_DEMAND.value, Act.REQ_KEYFRAME.value]
        )
        wake_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(wake_msgs), 2)
        self.assertEqual(wake_msgs[0], {"action": Act.SHARE_DEMAND.value, "active": True})
        self.assertEqual(wake_msgs[1]["action"], Act.REQ_KEYFRAME.value)
        self.assertLess(wake_ms, 50.0, f"SHARE_DEMAND 唤醒延迟过高: {wake_ms:.2f} ms")

        # 1→0 断开暂停延迟同样必须小于 50 ms
        t1 = time.perf_counter()
        self.assertTrue(rt.drop_client(viewer_srv, "延迟测试断开"))
        pause_msgs = self._recv_until_actions(sharer_cli, [Act.SHARE_DEMAND.value])
        pause_ms = (time.perf_counter() - t1) * 1000.0
        self.assertEqual(pause_msgs[0], {"action": Act.SHARE_DEMAND.value, "active": False})
        self.assertLess(pause_ms, 50.0, f"SHARE_DEMAND 暂停延迟过高: {pause_ms:.2f} ms")


if __name__ == "__main__":
    unittest.main()
