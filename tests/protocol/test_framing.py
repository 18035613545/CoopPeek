# -*- coding: utf-8 -*-
"""保护 v3 帧布局、增量解包与本地收发契约。"""

import json
import select
import socket
import ssl
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cooppeek.core.constants import (
    CODEC_HEVC,
    MAX_CTRL_PAYLOAD,
    MAX_PAYLOAD,
    MSG_CTRL,
    MSG_FRAME,
    MSG_VIDEO,
)
from cooppeek.protocol import framing
from cooppeek.protocol.tls import (
    build_server_ssl_context,
    ensure_host_certificate,
    wrap_client_socket,
    wrap_server_socket,
)


class TestFraming(unittest.TestCase):
    def test_frame_and_video_wire_layout(self) -> None:
        frame = framing.pack_frame(memoryview(b"jpg"), ts=42)
        self.assertEqual(frame, bytes.fromhex("01 0000000b 000000000000002a") + b"jpg")
        buf = framing.RecvBuffer()
        buf.extend(frame)
        self.assertEqual(buf.pop(), (MSG_FRAME, frame[5:], None))
        self.assertEqual(len(buf), 0)

        video = framing.pack_video(b"nal", ts=42, keyframe=True, codec=CODEC_HEVC, seq=2**32 + 7)
        self.assertEqual(
            video, bytes.fromhex("03 00000011 000000000000002a 02 01 00000007") + b"nal"
        )
        buf.extend(video)
        item = buf.pop(frozenset({MSG_VIDEO}))
        assert item is not None
        kind, payload, raw = item
        self.assertEqual((kind, bytes(payload), raw), (MSG_VIDEO, video[5:], video))
        self.assertEqual(len(buf), 0)
        self.assertEqual(framing.peek_video_header(memoryview(video)[5:]), (42, CODEC_HEVC, 1, 7))
        packet = framing.parse_video(video[5:])
        self.assertEqual(packet.nal, b"nal")
        self.assertTrue(packet.is_keyframe)
        self.assertFalse(framing.parse_video(framing.pack_video(b"nal", ts=0)[5:]).is_keyframe)

    def test_partial_and_coalesced_packets(self) -> None:
        video = framing.pack_video(b"nal", ts=1)
        ctrl = framing.pack_msg({"action": "ping"})
        buf = framing.RecvBuffer()
        for idx, byte in enumerate(video[:-1], 1):
            with self.subTest(prefix_len=idx):
                buf.extend(bytes((byte,)))
                self.assertIsNone(buf.pop(frozenset({MSG_VIDEO})))
                self.assertEqual(len(buf), idx)

        buf.extend(video[-1:] + ctrl)
        item = buf.pop(frozenset({MSG_VIDEO}))
        assert item is not None
        kind, payload, raw = item
        self.assertEqual(kind, MSG_VIDEO)
        self.assertIsInstance(payload, memoryview)
        self.assertEqual(raw, video)
        self.assertEqual(len(buf), len(ctrl))
        self.assertEqual(buf.pop(), (MSG_CTRL, ctrl[5:], None))
        self.assertEqual(len(buf), 0)
        self.assertIsNone(buf.pop())
        # 接收缓冲区清空后，转交给消费者的视图仍然有效。
        self.assertEqual(bytes(payload), video[5:])

    def test_compaction_preserves_partial_next_packet(self) -> None:
        first = framing.pack_video(b"x" * 65536, ts=0)
        second = framing.pack_msg({"action": "ping"})
        buf = framing.RecvBuffer()
        buf.extend(first + second[:4])
        self.assertEqual(buf.pop(), (MSG_VIDEO, first[5:], None))
        self.assertEqual(len(buf), 4)
        self.assertIsNone(buf.pop())
        buf.extend(second[4:])
        self.assertEqual(buf.pop(), (MSG_CTRL, second[5:], None))

    def test_header_validation_and_payload_limit(self) -> None:
        for kind, size in (
            (MSG_CTRL, 0),
            (MSG_CTRL, MAX_CTRL_PAYLOAD + 1),
            (MSG_FRAME, MAX_PAYLOAD + 1),
            (MSG_VIDEO, MAX_PAYLOAD + 1),
            (0, 1),
        ):
            with self.subTest(kind=kind, size=size), self.assertRaises(ValueError):
                buf = framing.RecvBuffer()
                buf.extend(struct.pack(">BI", kind, size))
                buf.pop()
        for kind, size in (
            (MSG_CTRL, MAX_CTRL_PAYLOAD),
            (MSG_FRAME, MAX_PAYLOAD),
            (MSG_VIDEO, MAX_PAYLOAD),
        ):
            with self.subTest(kind=kind, size=size):
                buf = framing.RecvBuffer()
                buf.extend(struct.pack(">BI", kind, size))
                self.assertIsNone(buf.pop())
                self.assertEqual(len(buf), 5)

        # 缩小上限即可覆盖打包边界，避免为单测分配几十兆字节。
        with patch.object(framing, "MAX_PAYLOAD", 9):
            self.assertEqual(len(framing.pack_frame(b"x", ts=0)), 14)
            with self.assertRaises(ValueError):
                framing.pack_frame(b"xx", ts=0)
        with patch.object(framing, "MAX_CTRL_PAYLOAD", 32):
            self.assertLessEqual(len(framing.pack_msg({"a": 1})), 37)
            with self.assertRaises(ValueError):
                framing.pack_msg({"pad": "A" * 40})

    def test_recv_msg_rejects_oversized_control_header_before_reading_body(self) -> None:
        reader, writer = socket.socketpair()
        with reader, writer:
            reader.settimeout(1.0)
            # 仅写入 5 字节超限控制帧头（不发送 4 MiB 载荷），recv_msg 必须在读 body 前立即拒收。
            writer.sendall(struct.pack(">BI", MSG_CTRL, MAX_CTRL_PAYLOAD + 1))
            with self.assertRaises(ConnectionError):
                framing.recv_msg(reader, deadline=time.monotonic() + 1.0)

    def test_video_header_validation_and_sequence_wrap(self) -> None:
        for payload in (bytes(13), struct.pack(">QBBI", 0, 0, 0, 0)):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                framing.parse_video(payload)
        with self.assertRaises(ValueError):
            framing.pack_video(b"nal", ts=0, codec=0)

        counter = framing.SeqCounter(2**32 - 1)
        self.assertEqual([counter.next() for _ in range(3)], [2**32 - 1, 0, 1])

    def test_control_round_trip_and_non_object_rejection(self) -> None:
        msg = {"action": "ping", "text": "联机一眼"}
        reader, writer = socket.socketpair()
        with reader, writer:
            reader.settimeout(1.0)
            framing.send_msg(writer, msg)
            self.assertEqual(framing.recv_msg(reader), msg)
            payload = json.dumps(["ping"]).encode("utf-8")
            writer.sendall(struct.pack(">BI", MSG_CTRL, len(payload)) + payload)
            with self.assertRaises(ValueError):
                framing.recv_msg(reader)
            writer.sendall(struct.pack(">BI", MSG_FRAME, 8))
            with self.assertRaises(ConnectionError):
                framing.recv_msg(reader)

    def test_recv_exact_restores_timeout_and_reports_eof(self) -> None:
        reader, writer = socket.socketpair()
        with reader, writer:
            reader.settimeout(1.0)
            self.assertEqual(framing.recv_exact(reader, 0), b"")
            with self.assertRaises(ValueError):
                framing.recv_exact(reader, -1)
            with self.assertRaises(TimeoutError):
                framing.recv_exact(reader, 1, deadline=time.monotonic() - 1)
            self.assertEqual(reader.gettimeout(), 1.0)
            writer.sendall(b"ab")
            writer.shutdown(socket.SHUT_WR)
            with self.assertRaises(ConnectionError):
                framing.recv_exact(reader, 3, deadline=time.monotonic() + 2)
            self.assertEqual(reader.gettimeout(), 1.0)

    def test_message_pump_dispatches_control_and_raw_video_before_eof(self) -> None:
        control = framing.pack_msg({"action": "ping"})
        video = framing.pack_video(b"nal", ts=0)
        seen: list[tuple[int, bytes, bytes | None]] = []

        def on_message(kind: int, payload: bytes | memoryview, raw: bytes | None) -> None:
            seen.append((kind, bytes(payload), raw))

        reader, writer = socket.socketpair()
        with reader, writer:
            writer.sendall(control + video)
            writer.shutdown(socket.SHUT_WR)
            reason = framing.message_pump(
                reader,
                should_stop=lambda: False,
                on_idle=lambda now, buf: "空闲超时",
                on_message=on_message,
                on_eof=lambda: "连接结束",
                raw_kinds=(MSG_VIDEO,),
            )
        self.assertEqual(reason, "连接结束")
        self.assertEqual(seen, [(MSG_CTRL, control[5:], None), (MSG_VIDEO, video[5:], video)])

    def test_handshake_magic_on_both_ends(self) -> None:
        # 预写对端握手字节，让两端都可独立验证且无需启动线程。
        for handshake, incoming, outgoing in (
            (framing.client_handshake, b"OK03", b"CP03"),
            (framing.server_handshake, b"CP03", b"OK03"),
        ):
            with self.subTest(handshake=handshake.__name__):
                endpoint, peer = socket.socketpair()
                with endpoint, peer:
                    peer.settimeout(1.0)
                    peer.sendall(incoming)
                    handshake(endpoint, time.monotonic() + 2)
                    self.assertEqual(framing.recv_exact(peer, 4), outgoing)
                    self.assertIsNone(endpoint.gettimeout())

    def _make_tls_pair(self) -> tuple[ssl.SSLSocket, ssl.SSLSocket]:
        """建立本地回环 TLS 1.3 客户端与服务端套接字对。"""
        cert_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cert_tmp.cleanup)
        cert_path, key_path, cert_fp = ensure_host_certificate(cert_tmp.name)
        srv_ctx = build_server_ssl_context(cert_path, key_path)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        cli_raw = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        acc_raw, _ = srv.accept()
        srv.close()

        srv_box: list[ssl.SSLSocket] = []
        srv_err: list[BaseException] = []

        def _accept() -> None:
            try:
                srv_box.append(wrap_server_socket(acc_raw, srv_ctx, timeout=3.0))
            except BaseException as exc:
                srv_err.append(exc)

        th = threading.Thread(target=_accept, daemon=True)
        th.start()
        cli_ssl, _ = wrap_client_socket(cli_raw, expected_fp=cert_fp, timeout=3.0)
        th.join(timeout=3.0)
        if srv_err:
            cli_ssl.close()
            raise srv_err[0]
        srv_ssl = srv_box[0]
        self.addCleanup(cli_ssl.close)
        self.addCleanup(srv_ssl.close)
        return cli_ssl, srv_ssl

    def test_message_pump_drains_20_tls13_video_records_in_single_batch(self) -> None:
        cli_ssl, srv_ssl = self._make_tls_pair()
        self.assertEqual(cli_ssl.version(), "TLSv1.3")

        payload = b"V" * 4096
        for seq in range(1, 21):
            srv_ssl.sendall(framing.pack_video(payload, ts=seq, keyframe=(seq == 1), seq=seq))
        # 等待全部 20 条 TLS 记录进入本机内核缓冲，再启动消息泵排空。
        time.sleep(0.03)

        events: list[str] = []
        batches: list[int] = []
        cur_batch = 0
        total_msgs = 0

        def on_rx(_now: float) -> None:
            events.append("rx")

        def on_buf(stage: str, _buf: framing.RecvBuffer, _now: float, _n: int) -> None:
            events.append(f"buf:{stage}")

        def on_chunk() -> None:
            nonlocal cur_batch
            cur_batch = 0
            events.append("chunk")

        def on_message(kind: int, _payload: bytes | memoryview, _raw: bytes | None) -> str | None:
            nonlocal cur_batch, total_msgs
            self.assertEqual(kind, MSG_VIDEO)
            cur_batch += 1
            total_msgs += 1
            return None

        def on_batch(_buf: framing.RecvBuffer) -> None:
            batches.append(cur_batch)
            events.append("batch")

        def on_tick(_now: float, _buf: framing.RecvBuffer) -> str | None:
            events.append("tick")
            return "done" if total_msgs >= 20 else None

        reason = framing.message_pump(
            cli_ssl,
            should_stop=lambda: False,
            on_idle=lambda _now, _buf: "idle",
            on_rx=on_rx,
            on_buf=on_buf,
            on_chunk=on_chunk,
            on_message=on_message,
            on_batch=on_batch,
            on_tick=on_tick,
            max_drain_bytes=256 * 1024,
            max_drain_reads=32,
        )
        self.assertEqual(reason, "done")
        # 回归保护：若退回单次 recv，20 条 TLS 1.3 记录会分裂成 20 个单帧批次。
        self.assertEqual(batches, [20])
        self.assertEqual(events, ["rx", "buf:pre_empty", "chunk", "batch", "buf:post", "tick"])

    def test_message_pump_default_disabled_drain_and_caps(self) -> None:
        cli_ssl, srv_ssl = self._make_tls_pair()
        payload = b"B" * 4096
        for seq in range(1, 11):
            srv_ssl.sendall(framing.pack_video(payload, ts=seq, seq=seq))
        time.sleep(0.03)

        # 默认参数（max_drain_bytes=0, max_drain_reads=0）保持单次读取行为，保护 server 语义。
        batches_default: list[int] = []
        cur = 0
        seen = 0

        def _on_chunk() -> None:
            nonlocal cur
            cur = 0

        def _on_msg(_k: int, _p: bytes | memoryview, _r: bytes | None) -> None:
            nonlocal cur, seen
            cur += 1
            seen += 1

        def _on_batch(_buf: framing.RecvBuffer) -> None:
            batches_default.append(cur)

        reason = framing.message_pump(
            cli_ssl,
            should_stop=lambda: False,
            on_idle=lambda _now, _buf: "idle",
            on_chunk=_on_chunk,
            on_message=_on_msg,
            on_batch=_on_batch,
            on_tick=lambda _now, _buf: "stop" if seen >= 3 else None,
        )
        self.assertEqual(reason, "stop")
        self.assertEqual(batches_default, [1, 1, 1])

        # 启用有界排空且限制 max_drain_reads=2：每次最多读 1+2=3 条记录，不饿死 on_tick。
        batches_capped: list[int] = []
        ticks = 0

        def _on_batch_cap(_buf: framing.RecvBuffer) -> None:
            batches_capped.append(cur)

        def _on_tick_cap(_now: float, _buf: framing.RecvBuffer) -> str | None:
            nonlocal ticks
            ticks += 1
            return "done" if seen >= 10 else None

        reason2 = framing.message_pump(
            cli_ssl,
            should_stop=lambda: False,
            on_idle=lambda _now, _buf: "idle",
            on_chunk=_on_chunk,
            on_message=_on_msg,
            on_batch=_on_batch_cap,
            on_tick=_on_tick_cap,
            max_drain_bytes=256 * 1024,
            max_drain_reads=2,
        )
        self.assertEqual(reason2, "done")
        self.assertTrue(all(size <= 3 for size in batches_capped))
        self.assertEqual(sum(batches_capped), 7)
        self.assertGreaterEqual(ticks, 3)

    def test_message_pump_partial_tls_record_no_block_and_eof_after_buffered(self) -> None:
        """半条 TLS 记录绝不阻塞排空循环；后续排空遇到 EOF 时先交付已缓冲消息再触发 on_eof。"""
        cert_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cert_tmp.cleanup)
        cert_path, key_path, cert_fp = ensure_host_certificate(cert_tmp.name)
        srv_ctx = build_server_ssl_context(cert_path, key_path)

        # 建立本地字节级可控中继：srv_ssl <-> relay_a / relay_b <-> cli_ssl
        srv_listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_listen.bind(("127.0.0.1", 0))
        srv_listen.listen(1)
        cli_listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cli_listen.bind(("127.0.0.1", 0))
        cli_listen.listen(1)
        self.addCleanup(srv_listen.close)
        self.addCleanup(cli_listen.close)

        relay_to_srv = socket.create_connection(("127.0.0.1", srv_listen.getsockname()[1]), 3.0)
        srv_raw, _ = srv_listen.accept()
        cli_raw = socket.create_connection(("127.0.0.1", cli_listen.getsockname()[1]), 3.0)
        relay_to_cli, _ = cli_listen.accept()
        for s in (relay_to_srv, srv_raw, cli_raw, relay_to_cli):
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.addCleanup(s.close)

        handshake_done = threading.Event()
        relay_stop = threading.Event()
        self.addCleanup(relay_stop.set)

        def _handshake_relay() -> None:
            while not handshake_done.is_set() and not relay_stop.is_set():
                r, _, _ = select.select([relay_to_srv, relay_to_cli], [], [], 0.01)
                for src in r:
                    dst = relay_to_cli if src is relay_to_srv else relay_to_srv
                    chunk = src.recv(65536)
                    if not chunk:
                        return
                    dst.sendall(chunk)

        relay_th = threading.Thread(target=_handshake_relay, daemon=True)
        relay_th.start()

        srv_box: list[ssl.SSLSocket] = []

        def _srv_wrap() -> None:
            srv_box.append(wrap_server_socket(srv_raw, srv_ctx, timeout=3.0))

        srv_th = threading.Thread(target=_srv_wrap, daemon=True)
        srv_th.start()
        cli_ssl, _ = wrap_client_socket(cli_raw, expected_fp=cert_fp, timeout=3.0)
        srv_th.join(timeout=3.0)
        handshake_done.set()
        relay_th.join(timeout=1.0)
        srv_ssl = srv_box[0]
        self.addCleanup(cli_ssl.close)
        self.addCleanup(srv_ssl.close)

        # 服务端写入两条 4 KiB 帧，中继先截获密文，仅转发「完整第 1 条 + 第 2 条前 12 字节」
        frame1 = framing.pack_video(b"1" * 4096, ts=1, keyframe=True, seq=1)
        frame2 = framing.pack_video(b"2" * 4096, ts=2, seq=2)
        srv_ssl.sendall(frame1)
        time.sleep(0.02)
        relay_to_srv.settimeout(1.0)
        cipher1 = relay_to_srv.recv(65536)
        srv_ssl.sendall(frame2)
        time.sleep(0.02)
        cipher2 = relay_to_srv.recv(65536)
        self.assertGreater(len(cipher2), 20)

        # 放行完整记录 1 + 半条记录 2，验证排空循环遇到半条 TLS 记录立即退出而非阻塞
        relay_to_cli.sendall(cipher1 + cipher2[:12])

        cli_ssl.settimeout(3.0)
        batches: list[list[int]] = []
        cur_seqs: list[int] = []
        batch_times: list[float] = []
        eof_seen: list[int] = []
        t_start = time.monotonic()

        def _on_chunk() -> None:
            cur_seqs.clear()

        def _on_msg(_kind: int, payload: bytes | memoryview, _raw: bytes | None) -> None:
            pkt = framing.parse_video(payload)
            cur_seqs.append(pkt.seq)

        def _on_batch(_buf: framing.RecvBuffer) -> None:
            batches.append(list(cur_seqs))
            batch_times.append(time.monotonic() - t_start)
            if len(batches) == 1:
                # 收到第 1 批后，补齐记录 2 的剩余密文并立即关闭写入端制造排空期 EOF
                relay_to_cli.sendall(cipher2[12:])
                relay_to_cli.shutdown(socket.SHUT_WR)

        def _on_eof() -> str:
            eof_seen.append(sum(len(b) for b in batches))
            return "eof_after_drain"

        reason = framing.message_pump(
            cli_ssl,
            should_stop=lambda: False,
            on_idle=lambda _now, _buf: "idle",
            on_chunk=_on_chunk,
            on_message=_on_msg,
            on_batch=_on_batch,
            on_eof=_on_eof,
            max_drain_bytes=256 * 1024,
            max_drain_reads=32,
        )
        self.assertEqual(reason, "eof_after_drain")
        self.assertEqual(batches, [[1], [2]])
        # 第 1 批必须在半条 TLS 记录下立即交付，不得阻塞到 3s 超时。
        self.assertLess(batch_times[0], 0.3)
        # on_eof 触发时，第 2 帧已完整交付。
        self.assertEqual(eof_seen, [2])

    def test_message_pump_steady_state_single_frame_zero_wait(self) -> None:
        cli_ssl, srv_ssl = self._make_tls_pair()
        srv_ssl.sendall(framing.pack_video(b"S" * 1024, ts=1, keyframe=True, seq=1))

        rx_at = 0.0
        batch_at = 0.0
        batches: list[int] = []
        cur = 0

        def _on_rx(now: float) -> None:
            nonlocal rx_at
            rx_at = now

        def _on_chunk() -> None:
            nonlocal cur
            cur = 0

        def _on_msg(_k: int, _p: bytes | memoryview, _r: bytes | None) -> None:
            nonlocal cur
            cur += 1

        def _on_batch(_buf: framing.RecvBuffer) -> None:
            nonlocal batch_at
            batch_at = time.monotonic()
            batches.append(cur)

        reason = framing.message_pump(
            cli_ssl,
            should_stop=lambda: False,
            on_idle=lambda _now, _buf: "idle",
            on_rx=_on_rx,
            on_chunk=_on_chunk,
            on_message=_on_msg,
            on_batch=_on_batch,
            on_tick=lambda _now, _buf: "done",
            max_drain_bytes=256 * 1024,
            max_drain_reads=32,
        )
        self.assertEqual(reason, "done")
        self.assertEqual(batches, [1])
        self.assertLess(batch_at - rx_at, 0.05)

    def test_send_with_timeout_restores_timeout_under_lock(self) -> None:
        events: list[tuple[str, object]] = []
        lock = threading.Lock()

        class _Sock:
            def __init__(self, initial: float | None) -> None:
                self._timeout = initial

            def gettimeout(self) -> float | None:
                events.append(("get", lock.locked()))
                return self._timeout

            def settimeout(self, value: float | None) -> None:
                events.append(("set", (value, lock.locked())))
                self._timeout = value

            def sendall(self, data: bytes) -> None:
                events.append(("send", (data, lock.locked())))

        sock = _Sock(1.5)
        framing.send_with_timeout(sock, lock, b"payload", 3.0)
        self.assertFalse(lock.locked())
        self.assertEqual(sock._timeout, 1.5)
        self.assertEqual(
            events,
            [
                ("get", True),
                ("set", (3.0, True)),
                ("send", (b"payload", True)),
                ("set", (1.5, True)),
            ],
        )

        # lock 为 None 时也应完成临时超时切换与还原。
        sock_nolock = _Sock(None)
        events.clear()
        framing.send_with_timeout(sock_nolock, None, b"raw", 5.0)
        self.assertIsNone(sock_nolock._timeout)
        self.assertEqual(
            events,
            [
                ("get", False),
                ("set", (5.0, False)),
                ("send", (b"raw", False)),
                ("set", (None, False)),
            ],
        )

    def test_send_with_timeout_restore_safety_and_oserror_propagation(self) -> None:
        lock = threading.Lock()

        class _Sock:
            def __init__(
                self,
                *,
                fail_send: OSError | None = None,
                fail_get: bool = False,
                fail_restore: bool = False,
            ) -> None:
                self._timeout: float | None = 2.0
                self._fail_send = fail_send
                self._fail_get = fail_get
                self._fail_restore = fail_restore
                self.set_calls: list[float | None] = []
                self.sent: list[bytes] = []

            def gettimeout(self) -> float | None:
                if self._fail_get:
                    raise OSError("gettimeout failed")
                return self._timeout

            def settimeout(self, value: float | None) -> None:
                self.set_calls.append(value)
                if self._fail_restore and len(self.set_calls) == 2:
                    raise OSError("restore failed")
                self._timeout = value

            def sendall(self, data: bytes) -> None:
                self.sent.append(data)
                if self._fail_send is not None:
                    raise self._fail_send

        # 1) 正常发送后 finally 还原超时失败时，不应向上抛错。
        sock_restore_err = _Sock(fail_restore=True)
        framing.send_with_timeout(sock_restore_err, lock, b"ok", 5.0)
        self.assertEqual(sock_restore_err.sent, [b"ok"])
        self.assertEqual(sock_restore_err.set_calls, [5.0, 2.0])

        # 2) sendall 抛 OSError 且 finally 还原也失败时，原 OSError 不被掩盖。
        sock_both_err = _Sock(fail_send=BrokenPipeError("pipe broken"), fail_restore=True)
        with self.assertRaisesRegex(BrokenPipeError, "pipe broken"):
            framing.send_with_timeout(sock_both_err, lock, b"bad", 5.0)
        self.assertEqual(sock_both_err.set_calls, [5.0, 2.0])
        self.assertFalse(lock.locked())

        # 3) sendall 抛 OSError 且还原正常时，超时恢复并继续传播原错误。
        sock_send_err = _Sock(fail_send=ConnectionResetError("peer reset"))
        with self.assertRaisesRegex(ConnectionResetError, "peer reset"):
            framing.send_with_timeout(sock_send_err, lock, b"bad", 5.0)
        self.assertEqual(sock_send_err._timeout, 2.0)
        self.assertEqual(sock_send_err.set_calls, [5.0, 2.0])

        # 4) 保存超时阶段失败时，saved 保持 False，跳过 finally 还原但仍尝试发送。
        sock_get_err = _Sock(fail_get=True)
        framing.send_with_timeout(sock_get_err, lock, b"still-sent", 5.0)
        self.assertEqual(sock_get_err.sent, [b"still-sent"])
        self.assertEqual(sock_get_err.set_calls, [])
