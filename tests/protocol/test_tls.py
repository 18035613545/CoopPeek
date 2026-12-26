# -*- coding: utf-8 -*-
"""CP03 强制 TLS 1.3、主机证书持久化、指纹固定、TOFU、隧道自检与被动抓包验证测试。"""

from __future__ import annotations

import copy
import os
import re
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.core.win32 import restrict_file_to_current_user as real_restrict_file
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import _accept_loop, bind_listener, handle_client, start_tunnel_selfcheck
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.framing import pack_frame
from cooppeek.protocol.invite import make_invite, parse_invite
from cooppeek.protocol.tls import (
    CertificatePinError,
    build_server_ssl_context,
    ensure_host_certificate,
    format_fingerprint,
    normalize_fingerprint,
    wrap_client_socket,
)
from cooppeek.viewer.channel import Channel
from cooppeek.viewer.controller import ViewerController


class _PassiveTcpTap:
    """回环被动 TCP 透明代理：双向原样转发并记录所有明文线字节，模拟 LAN/SakuraFrp 旁路窃听者。"""

    def __init__(self, target_host: str, target_port: int) -> None:
        self._target = (target_host, target_port)
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self.port = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._wire = bytearray()
        self._th = threading.Thread(target=self._serve, daemon=True)
        self._th.start()

    @property
    def wire_bytes(self) -> bytes:
        with self._lock:
            return bytes(self._wire)

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while not self._stop.is_set():
                chunk = src.recv(65536)
                if not chunk:
                    break
                with self._lock:
                    self._wire.extend(chunk)
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                cli, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                upstream = socket.create_connection(self._target, timeout=3.0)
            except OSError:
                cli.close()
                continue
            threading.Thread(target=self._pipe, args=(cli, upstream), daemon=True).start()
            threading.Thread(target=self._pipe, args=(upstream, cli), daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._th.join(timeout=1.5)


class TestTlsCertAndPinning(unittest.TestCase):
    def test_host_cert_generation_persistence_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert1, key1, fp1 = ensure_host_certificate(tmp)
            self.assertTrue(os.path.isfile(cert1))
            self.assertTrue(os.path.isfile(key1))
            self.assertEqual(len(fp1), 64)
            self.assertEqual(normalize_fingerprint(format_fingerprint(fp1)), fp1)

            if sys.platform != "win32":
                mode = stat.S_IMODE(os.stat(key1).st_mode)
                self.assertEqual(mode, 0o600)

            # 再次启动须复用已持久化证书，指纹保持稳定
            cert2, key2, fp2 = ensure_host_certificate(tmp)
            self.assertEqual((cert1, key1, fp1), (cert2, key2, fp2))

            # 私钥损坏时自动重新生成有效证书
            with open(key1, "wb") as stream:
                stream.write(b"corrupt-key")
            _cert3, _key3, fp3 = ensure_host_certificate(tmp)
            self.assertEqual(len(fp3), 64)
            self.assertNotEqual(fp3, fp1)

    def test_host_key_restricts_temp_before_write_and_final_key_but_not_cert(self) -> None:
        """私钥须在写入前先收紧临时文件权限，替换后与复用校验时亦收紧 host.key，且不影响 host.crt。"""
        with tempfile.TemporaryDirectory() as tmp:
            recorded: list[tuple[str, int]] = []

            def _record_and_restrict(path: str) -> bool:
                recorded.append((path, os.path.getsize(path)))
                return real_restrict_file(path)

            with patch(
                "cooppeek.protocol.tls.restrict_file_to_current_user",
                side_effect=_record_and_restrict,
            ):
                cert_path, key_path, fp1 = ensure_host_certificate(tmp)

            self.assertEqual(len(recorded), 2)
            tmp_call_path, tmp_size_at_call = recorded[0]
            final_call_path, final_size_at_call = recorded[1]
            self.assertTrue(tmp_call_path.startswith(key_path + "."))
            self.assertTrue(tmp_call_path.endswith(".tmp"))
            self.assertEqual(tmp_size_at_call, 0)
            self.assertEqual(final_call_path, key_path)
            self.assertGreater(final_size_at_call, 0)
            for call_path, _ in recorded:
                self.assertNotIn(os.path.basename(cert_path), os.path.basename(call_path))
            if sys.platform != "win32":
                self.assertEqual(stat.S_IMODE(os.stat(key_path).st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(os.stat(cert_path).st_mode), 0o644)

            # 再次调用复用已有证书时，须对既有 host.key 再次收紧权限
            recorded.clear()
            with patch(
                "cooppeek.protocol.tls.restrict_file_to_current_user",
                side_effect=_record_and_restrict,
            ):
                cert2, key2, fp2 = ensure_host_certificate(tmp)
            self.assertEqual((cert2, key2, fp2), (cert_path, key_path, fp1))
            self.assertEqual([p for p, _ in recorded], [key_path])

    def test_host_key_acl_failure_fails_closed_and_cleans_temp_file(self) -> None:
        """临时文件或最终密钥路径 ACL 收紧失败时须 fail-closed 抛 OSError 且不残留 .tmp 文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch("cooppeek.protocol.tls.restrict_file_to_current_user", return_value=False),
                self.assertRaises(OSError),
            ):
                ensure_host_certificate(tmp)
            remaining = os.listdir(tmp)
            self.assertFalse(any(name.endswith(".tmp") for name in remaining), remaining)
            self.assertNotIn("host.key", remaining)
            self.assertNotIn("host.crt", remaining)

        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch(
                    "cooppeek.protocol.tls.restrict_file_to_current_user",
                    side_effect=[True, False],
                ),
                self.assertRaises(OSError),
            ):
                ensure_host_certificate(tmp)
            remaining = os.listdir(tmp)
            self.assertFalse(any(name.endswith(".tmp") for name in remaining), remaining)
            self.assertNotIn("host.crt", remaining)

    def test_existing_cert_valid_logs_warning_when_key_acl_tightening_fails(self) -> None:
        """既有证书有效但收紧 host.key ACL 失败时记录告警且不轮换已有指纹。"""
        with tempfile.TemporaryDirectory() as tmp:
            cert1, key1, fp1 = ensure_host_certificate(tmp)
            logger = Mock()
            with (
                patch(
                    "cooppeek.protocol.tls.restrict_file_to_current_user", return_value=False
                ) as mock_restrict,
                patch("cooppeek.protocol.tls.get_logger", return_value=logger),
            ):
                cert2, key2, fp2 = ensure_host_certificate(tmp)
            self.assertEqual((cert2, key2, fp2), (cert1, key1, fp1))
            mock_restrict.assert_called_once_with(key1)
            logger.warning.assert_called_once()

    def test_ensure_host_certificate_logs_full_formatted_fingerprint_on_generate_and_load(
        self,
    ) -> None:
        """首次生成与复用加载主机证书时均须在日志输出完整格式化 SHA-256 指纹。"""
        with tempfile.TemporaryDirectory() as tmp:
            logger = Mock()
            with patch("cooppeek.protocol.tls.get_logger", return_value=logger):
                _c1, _k1, fp1 = ensure_host_certificate(tmp)
            formatted = format_fingerprint(fp1)
            gen_logs = [call.args[0] % call.args[1:] for call in logger.info.call_args_list]
            self.assertTrue(any(formatted in line for line in gen_logs), gen_logs)

            logger.reset_mock()
            with patch("cooppeek.protocol.tls.get_logger", return_value=logger):
                _c2, _k2, fp2 = ensure_host_certificate(tmp)
            self.assertEqual(fp2, fp1)
            load_logs = [call.args[0] % call.args[1:] for call in logger.info.call_args_list]
            self.assertTrue(any(formatted in line for line in load_logs), load_logs)

    def test_certificate_pin_error_structured_metadata(self) -> None:
        """CertificatePinError 应携带 reason/expected_fp/peer_fp 供上层区分故障类型。"""
        with tempfile.TemporaryDirectory() as tmp:
            cert_path, key_path, host_fp = ensure_host_certificate(tmp)
            ctx = build_server_ssl_context(cert_path, key_path)

            # 1) pin_mismatch
            s_srv, s_cli = socket.socketpair()
            self.addCleanup(s_srv.close)
            wrong_fp = ("0" if host_fp[0] != "0" else "1") + host_fp[1:]

            def _srv_accept(sock: socket.socket) -> None:
                try:
                    tls_s = ctx.wrap_socket(sock, server_side=True)
                    try:
                        tls_s.recv(16)
                    finally:
                        tls_s.close()
                except BaseException:
                    pass

            th = threading.Thread(target=_srv_accept, args=(s_srv,), daemon=True)
            th.start()
            with self.assertRaises(CertificatePinError) as cm_mismatch:
                wrap_client_socket(s_cli, expected_fp=wrong_fp, timeout=3.0)
            th.join(timeout=2.0)
            self.assertEqual(cm_mismatch.exception.reason, "pin_mismatch")
            self.assertEqual(cm_mismatch.exception.expected_fp, wrong_fp)
            self.assertEqual(cm_mismatch.exception.peer_fp, host_fp)

            # 2) invalid_pin
            s_srv2, s_cli2 = socket.socketpair()
            self.addCleanup(s_srv2.close)
            with self.assertRaises(CertificatePinError) as cm_invalid:
                wrap_client_socket(s_cli2, expected_fp="not-valid-hex", timeout=3.0)
            self.assertEqual(cm_invalid.exception.reason, "invalid_pin")
            self.assertEqual(cm_invalid.exception.expected_fp, "not-valid-hex")
            self.assertEqual(cm_invalid.exception.peer_fp, "")

            # 3) missing_cert
            from cooppeek.protocol.tls import cert_fingerprint_from_der

            with self.assertRaises(CertificatePinError) as cm_missing:
                cert_fingerprint_from_der(b"")
            self.assertEqual(cm_missing.exception.reason, "missing_cert")

    def test_tls13_handshake_pinning_and_mismatch_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert_path, key_path, host_fp = ensure_host_certificate(tmp)
            ctx = build_server_ssl_context(cert_path, key_path)

            # 1) 正确指纹通过 TLS 1.3 握手
            s_srv, s_cli = socket.socketpair()
            self.addCleanup(s_srv.close)
            srv_err: list[BaseException] = []

            def _srv_accept(sock: socket.socket) -> None:
                try:
                    tls_s = ctx.wrap_socket(sock, server_side=True)
                    try:
                        tls_s.recv(16)
                    finally:
                        tls_s.close()
                except BaseException as exc:
                    srv_err.append(exc)

            th = threading.Thread(target=_srv_accept, args=(s_srv,), daemon=True)
            th.start()
            tls_cli, peer_fp = wrap_client_socket(s_cli, expected_fp=host_fp, timeout=3.0)
            try:
                self.assertEqual(peer_fp, host_fp)
                if getattr(ssl, "HAS_TLSv1_3", False):
                    self.assertEqual(tls_cli.version(), "TLSv1.3")
            finally:
                tls_cli.close()
            th.join(timeout=2.0)
            self.assertEqual(srv_err, [])

            # 2) 指纹不匹配必须 fail-closed 抛出 CertificatePinError
            s_srv2, s_cli2 = socket.socketpair()
            self.addCleanup(s_srv2.close)
            wrong_fp = ("0" if host_fp[0] != "0" else "1") + host_fp[1:]
            th2 = threading.Thread(target=_srv_accept, args=(s_srv2,), daemon=True)
            th2.start()
            with self.assertRaises(CertificatePinError):
                wrap_client_socket(s_cli2, expected_fp=wrong_fp, timeout=3.0)
            th2.join(timeout=2.0)

    def test_passive_tcp_tap_cannot_read_reg_proof_dk_or_jpeg(self) -> None:
        """验收核心证明：旁路被动 TCP 抓包只能看到 TLS 密文，看不到 reg_proof、dk 或 JPEG 标记。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cert_dir = os.path.join(tmp.name, "certs")
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        host_port = probe.getsockname()[1]
        probe.close()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = host_port
        cfg["host"]["auth"]["enabled"] = True
        cfg["host"]["auth"]["allow_register"] = "bootstrap"
        rt = HostRuntime(cfg, accounts=store, cert_dir=cert_dir)
        self.addCleanup(rt.shutdown)

        servers = bind_listener(rt)
        self.assertIsNotNone(servers)
        assert servers is not None
        accept_th = threading.Thread(target=_accept_loop, args=(servers, rt), daemon=True)
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        tap = _PassiveTcpTap("127.0.0.1", host_port)
        self.addCleanup(tap.close)

        # 通过 CP3: 邀请码携带主机证书指纹，经旁路抓包代理完成注册与 JPEG 帧传输
        invite_code = make_invite(
            "127.0.0.1:%d" % tap.port,
            room_name="加密小队",
            cert_fp=rt.get_cert_fingerprint(),
        )
        info = parse_invite(invite_code)
        self.assertEqual(info.cert_fp, rt.get_cert_fingerprint())

        ch = Channel("加密注册", info.addr, cert_fp=info.cert_fp, auto_start=False)
        tls_sock = ch._open_and_handshake("127.0.0.1", tap.port)
        self.addCleanup(tls_sock.close)
        reply = ch._auth_via_challenge(tls_sock, "register", "alice", "SuperSecretPass!99")
        self.assertTrue(reply.get("ok"), reply)
        self.assertEqual(store.count(), 1)

        # 同时在 TLS 隧道中发送一帧含典型 JPEG SOI/EOI 标记的帧数据
        fake_jpeg = b"\xff\xd8\xff\xe0JFIF_PLAINTEXT_MARKER" + b"\x42" * 128 + b"\xff\xd9"
        tls_sock.sendall(pack_frame(fake_jpeg, ts=123456))
        time.sleep(0.1)

        wire = tap.wire_bytes
        self.assertGreater(len(wire), 64)
        # TLS Record Layer 头部（0x16 Handshake / 0x17 Application Data）
        self.assertEqual(wire[0], 0x16)
        match = re.search(rb'\{"action"\s*:\s*"reg_proof"[^}]*\}', wire)
        self.assertIsNone(match, "TLS 传输线上不应出现明文 reg_proof")
        self.assertNotIn(b"reg_proof", wire)
        self.assertNotIn(b'"dk"', wire)
        self.assertNotIn(b"SuperSecretPass!99", wire)
        self.assertNotIn(b"JFIF_PLAINTEXT_MARKER", wire)
        self.assertNotIn(b"CP03", wire)
        self.assertNotIn(b"OK03", wire)

    def test_tofu_persists_fingerprint_and_blocks_cert_rotation(self) -> None:
        """手工直连首次 TOFU 固定并写入配置；若主机更换证书，后续连接必须 fail-closed 拒绝。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")
        cert_dir_a = os.path.join(tmp.name, "certs_a")
        cert_dir_b = os.path.join(tmp.name, "certs_b")

        def _start_host(cert_dir: str) -> tuple[HostRuntime, int, threading.Event]:
            host_cfg = copy.deepcopy(DEFAULT_CONFIG)
            host_cfg["host"]["auth"]["enabled"] = False
            rt = HostRuntime(
                host_cfg,
                accounts=AccountStore(os.path.join(tmp.name, "acc.json")),
                cert_dir=cert_dir,
            )
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            srv.settimeout(0.2)
            port = srv.getsockname()[1]
            stop_ev = threading.Event()

            def _loop() -> None:
                while not stop_ev.is_set():
                    try:
                        cli, addr = srv.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    threading.Thread(
                        target=handle_client, args=(cli, addr, rt), daemon=True
                    ).start()

            threading.Thread(target=_loop, daemon=True).start()
            self.addCleanup(rt.shutdown)
            self.addCleanup(srv.close)
            self.addCleanup(stop_ev.set)
            return rt, port, stop_ev

        rt_a, port_a, _stop_a = _start_host(cert_dir_a)
        fp_a = rt_a.get_cert_fingerprint()

        viewer_cfg = copy.deepcopy(DEFAULT_CONFIG)
        viewer_cfg["viewer"]["channels"] = []
        ctrl = ViewerController(viewer_cfg, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl.shutdown)
        ctrl.add_channel("手工直连", "127.0.0.1:%d" % port_a, auto_start=False)
        ch = ctrl.channels[0]
        self.assertEqual(ch.cert_fp, "")

        # 首次连接 TOFU 固定并落盘
        sock1 = ch._open_and_handshake("127.0.0.1", port_a)
        sock1.close()
        self.assertEqual(ch.cert_fp, fp_a)

        reloaded = load_config(cfg_path)
        self.assertEqual(reloaded["viewer"]["channels"][0]["cert_fp"], fp_a)

        # 启动使用不同证书的新主机 B，用已固定 fp_a 的频道连接必须被拒绝
        rt_b, port_b, _stop_b = _start_host(cert_dir_b)
        self.assertNotEqual(rt_b.get_cert_fingerprint(), fp_a)
        with self.assertRaises(CertificatePinError):
            ch._open_and_handshake("127.0.0.1", port_b)

    def test_no_silent_plaintext_fallback_on_either_side(self) -> None:
        """服务端拒绝明文客户端，观看端拒绝明文服务端，均不允许静默回退明文。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        # 1) 观看端连接明文服务端 -> 抛 ssl.SSLError / OSError，绝不发 CP03
        plain_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        plain_srv.bind(("127.0.0.1", 0))
        plain_srv.listen(2)
        self.addCleanup(plain_srv.close)
        plain_port = plain_srv.getsockname()[1]
        received_by_plain: list[bytes] = []

        def _plain_host() -> None:
            conn, _ = plain_srv.accept()
            try:
                conn.settimeout(1.0)
                data = conn.recv(4096)
                received_by_plain.append(data)
                conn.sendall(b"OK03")
            except OSError:
                pass
            finally:
                conn.close()

        th = threading.Thread(target=_plain_host, daemon=True)
        th.start()
        ch = Channel("明文拒绝测试", "127.0.0.1:%d" % plain_port, auto_start=False)
        with self.assertRaises((ssl.SSLError, OSError)):
            ch._open_and_handshake("127.0.0.1", plain_port)
        th.join(timeout=2.0)
        self.assertTrue(received_by_plain)
        self.assertNotIn(b"CP03", received_by_plain[0])

        # 2) 明文客户端连接 TLS 服务端 -> 服务端关闭连接
        host_cfg = copy.deepcopy(DEFAULT_CONFIG)
        rt = HostRuntime(
            host_cfg, accounts=AccountStore(os.path.join(tmp.name, "a.json")), cert_dir=tmp.name
        )
        self.addCleanup(rt.shutdown)
        s_srv, s_cli = socket.socketpair()
        self.addCleanup(s_srv.close)
        self.addCleanup(s_cli.close)
        s_cli.settimeout(2.0)
        h_th = threading.Thread(
            target=handle_client, args=(s_srv, ("127.0.0.1", 55555), rt), daemon=True
        )
        h_th.start()
        # 发送完整的明文 CP03 握手 + 控制帧头（>= 5 字节），OpenSSL 须立即识别为非法 TLS 记录并拒绝
        s_cli.sendall(b"CP03\x02\x00\x00\x02{}")
        try:
            resp = s_cli.recv(64)
            self.assertNotIn(b"OK03", resp)
        except OSError:
            pass
        h_th.join(timeout=2.0)
        self.assertFalse(h_th.is_alive())

    def test_tunnel_selfcheck_succeeds_over_tls_and_detects_wrong_cert(self) -> None:
        """公网隧道自检在 TLS 1.3 + 本机指纹校验下通过，指向错误证书服务时报错。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cert_dir_host = os.path.join(tmp.name, "host_certs")
        cert_dir_other = os.path.join(tmp.name, "other_certs")

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = port
        cfg["host"]["frp"]["public_addr"] = "127.0.0.1:%d" % port
        rt = HostRuntime(
            cfg, accounts=AccountStore(os.path.join(tmp.name, "acc.json")), cert_dir=cert_dir_host
        )
        self.addCleanup(rt.shutdown)

        servers = bind_listener(rt)
        self.assertIsNotNone(servers)
        assert servers is not None
        accept_th = threading.Thread(target=_accept_loop, args=(servers, rt), daemon=True)
        accept_th.start()
        self.addCleanup(accept_th.join, 2.0)
        self.addCleanup(rt.stop_event.set)

        with patch.object(rt.frp, "is_running", return_value=True):
            start_tunnel_selfcheck(rt, port, delay=0.01)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                snap = rt.get_snapshot()
                if snap["net_status"]["state"] not in ("unknown", "busy"):
                    break
                time.sleep(0.02)
            self.assertEqual(rt.get_snapshot()["net_status"]["state"], "ok")

        # 指向使用不同证书的另一服务端时，自检必须判定为 fail
        other_cfg = copy.deepcopy(DEFAULT_CONFIG)
        other_rt = HostRuntime(
            other_cfg,
            accounts=AccountStore(os.path.join(tmp.name, "acc2.json")),
            cert_dir=cert_dir_other,
        )
        self.addCleanup(other_rt.shutdown)
        other_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        other_srv.bind(("127.0.0.1", 0))
        other_srv.listen(2)
        other_port = other_srv.getsockname()[1]
        self.addCleanup(other_srv.close)

        def _accept_one() -> None:
            try:
                cli, addr = other_srv.accept()
                handle_client(cli, addr, other_rt)
            except OSError:
                pass

        threading.Thread(target=_accept_one, daemon=True).start()
        cfg2 = copy.deepcopy(DEFAULT_CONFIG)
        cfg2["host"]["frp"]["public_addr"] = "127.0.0.1:%d" % other_port
        rt2 = HostRuntime(
            cfg2, accounts=AccountStore(os.path.join(tmp.name, "acc3.json")), cert_dir=cert_dir_host
        )
        self.addCleanup(rt2.shutdown)
        with patch.object(rt2.frp, "is_running", return_value=True):
            start_tunnel_selfcheck(rt2, port, delay=0.01)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if rt2.get_snapshot()["net_status"]["state"] not in ("unknown", "busy"):
                    break
                time.sleep(0.02)
            st = rt2.get_snapshot()["net_status"]
            self.assertEqual(st["state"], "fail")
            self.assertIn("证书", st["detail"])


if __name__ == "__main__":
    unittest.main()
