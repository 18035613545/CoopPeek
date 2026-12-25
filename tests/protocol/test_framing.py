# -*- coding: utf-8 -*-
"""保护 v3 帧布局、增量解包与本地收发契约。"""

import json
import socket
import struct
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
