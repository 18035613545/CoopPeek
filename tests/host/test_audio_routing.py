# -*- coding: utf-8 -*-
"""服务端音频能力协商门控、独立音频队列隔离、按 watch_source 路由与上行限速测试。"""

from __future__ import annotations

import copy
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from cooppeek.core.config import load_config
from cooppeek.core.constants import (
    CODEC_H264,
    CODEC_OPUS,
    DEFAULT_CONFIG,
    MSG_AUDIO,
    MSG_VIDEO,
    VIDEO_FLAG_KEY,
)
from cooppeek.host.client import ClientInfo, client_sender_loop
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import _forward_upstream_audio, route_audio
from cooppeek.protocol.framing import (
    RecvBuffer,
    pack_audio,
    pack_video,
    parse_audio,
    parse_video,
)


def _make_pair() -> tuple[socket.socket, socket.socket]:
    return socket.socketpair()


class TestAudioQueueAndSenderLoop(unittest.TestCase):
    def test_audio_queue_isolated_from_video_queue(self) -> None:
        s_send, s_recv = _make_pair()
        self.addCleanup(s_send.close)
        self.addCleanup(s_recv.close)
        s_recv.settimeout(2.0)

        info = ClientInfo(s_send, ("127.0.0.1", 10001))
        info.audio_capable = True
        rt = HostRuntime(copy.deepcopy(DEFAULT_CONFIG))

        # 先压入多帧视频（maxsize=1 保留最新关键帧）与 3 个音频包
        v_old = pack_video(b"old-delta", ts=100, keyframe=False, codec=CODEC_H264, seq=1)
        v_key = pack_video(b"key-frame", ts=101, keyframe=True, codec=CODEC_H264, seq=2)
        info.enqueue_frame(v_old)
        info.enqueue_frame(v_key)
        self.assertEqual(info.dropped_frames, 1)

        for seq in range(1, 4):
            info.enqueue_audio(
                pack_audio(b"opus-%d" % seq, ts=200 + seq * 20, codec=CODEC_OPUS, seq=seq)
            )

        t = threading.Thread(target=client_sender_loop, args=(s_send, info, rt), daemon=True)
        t.start()

        buf = RecvBuffer()
        received: list[tuple[int, bytes]] = []
        while len(received) < 4:
            chunk = s_recv.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                msg = buf.pop()
                if msg is None:
                    break
                kind, payload, _raw = msg
                received.append((kind, bytes(payload)))

        rt.stop_event.set()
        info.stop_sender()
        t.join(timeout=2.0)

        audio_seqs = [parse_audio(p).seq for k, p in received if k == MSG_AUDIO]
        video_frames = [parse_video(p) for k, p in received if k == MSG_VIDEO]
        self.assertEqual(audio_seqs, [1, 2, 3])
        self.assertEqual(len(video_frames), 1)
        self.assertEqual(video_frames[0].nal, b"key-frame")
        self.assertEqual(video_frames[0].flags, VIDEO_FLAG_KEY)

    def test_audio_queue_is_bounded_and_clearable(self) -> None:
        s1, s2 = _make_pair()
        self.addCleanup(s1.close)
        self.addCleanup(s2.close)
        info = ClientInfo(s1, ("127.0.0.1", 10002))
        info.audio_capable = True
        for seq in range(30):
            info.enqueue_audio(pack_audio(b"pkt", ts=seq * 20, codec=CODEC_OPUS, seq=seq))
        self.assertGreater(info.dropped_audio_packets, 0)
        info.clear_audio_queue()
        self.assertIsNone(info.consume_audio())


class TestAudioCapabilityGatingAndRouting(unittest.TestCase):
    def test_route_audio_gates_legacy_clients_and_filters_by_watch_source(self) -> None:
        socks = [_make_pair() for _ in range(3)]
        for a, b in socks:
            self.addCleanup(a.close)
            self.addCleanup(b.close)

        c_v31_local = ClientInfo(socks[0][0], ("127.0.0.1", 2001))
        c_v31_local.viewer_id = "viewer:1"
        c_v31_local.audio_capable = True
        c_v31_local.watch_source = "local"
        c_v31_local.sender_active = True

        c_v30_legacy = ClientInfo(socks[1][0], ("127.0.0.1", 2002))
        c_v30_legacy.viewer_id = "viewer:2"
        c_v30_legacy.audio_capable = False
        c_v30_legacy.watch_source = "local"
        c_v30_legacy.sender_active = True

        c_v31_peer = ClientInfo(socks[2][0], ("127.0.0.1", 2003))
        c_v31_peer.viewer_id = "viewer:3"
        c_v31_peer.audio_capable = True
        c_v31_peer.watch_source = "peer:2"
        c_v31_peer.sender_active = True

        rt = HostRuntime(copy.deepcopy(DEFAULT_CONFIG))
        rt.clients = {
            socks[0][0]: c_v31_local,
            socks[1][0]: c_v30_legacy,
            socks[2][0]: c_v31_peer,
        }
        pkt = pack_audio(b"host-opus", ts=1000, codec=CODEC_OPUS, seq=1)

        sent = route_audio(rt, "local", pkt)
        self.assertEqual(sent, 1)
        self.assertEqual(c_v31_local.consume_audio(), pkt)
        self.assertIsNone(c_v30_legacy.consume_audio())
        self.assertIsNone(c_v31_peer.consume_audio())

    def test_forward_upstream_audio_and_rate_limit(self) -> None:
        socks = [_make_pair() for _ in range(2)]
        for a, b in socks:
            self.addCleanup(a.close)
            self.addCleanup(b.close)

        sharer = ClientInfo(socks[0][0], ("127.0.0.1", 3001))
        sharer.share_id = "peer:1"
        sharer.audio_capable = True
        sharer.sender_active = True

        watcher = ClientInfo(socks[1][0], ("127.0.0.1", 3002))
        watcher.viewer_id = "viewer:1"
        watcher.audio_capable = True
        watcher.watch_source = "peer:1"
        watcher.sender_active = True

        rt = HostRuntime(copy.deepcopy(DEFAULT_CONFIG))
        rt.up_audio_max_pps = 2.0
        rt.up_audio_max_kbps = 256.0
        rt.clients = {
            socks[0][0]: sharer,
            socks[1][0]: watcher,
        }

        pkt1 = pack_audio(b"a" * 80, ts=100, codec=CODEC_OPUS, seq=1)
        pkt2 = pack_audio(b"b" * 80, ts=120, codec=CODEC_OPUS, seq=2)
        pkt3 = pack_audio(b"c" * 80, ts=140, codec=CODEC_OPUS, seq=3)

        _forward_upstream_audio(rt, sharer, pkt1[5:], pkt1)
        _forward_upstream_audio(rt, sharer, pkt2[5:], pkt2)
        # 超出 2 pps 上限应被限速丢弃
        _forward_upstream_audio(rt, sharer, pkt3[5:], pkt3)

        self.assertEqual(watcher.consume_audio(), pkt1)
        self.assertEqual(watcher.consume_audio(), pkt2)
        self.assertIsNone(watcher.consume_audio())
        # 发送者自身不会收到回环
        self.assertIsNone(sharer.consume_audio())


class TestHostRuntimeAudioConfig(unittest.TestCase):
    def test_set_audio_enabled_persists_to_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            with patch("cooppeek.core.config.config_path", return_value=str(cfg_path)):
                cfg: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
                rt = HostRuntime(cfg)
                self.assertFalse(rt.audio_enabled)
                self.assertFalse(rt.audio_enabled_evt.is_set())

                rt.set_audio_enabled(True, persist=True)
                self.assertTrue(rt.audio_enabled)
                self.assertTrue(rt.audio_enabled_evt.is_set())

                reloaded = load_config(str(cfg_path))
                self.assertTrue(reloaded["host"]["audio"]["enabled"])


if __name__ == "__main__":
    unittest.main()
