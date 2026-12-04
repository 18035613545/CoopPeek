# -*- coding: utf-8 -*-
"""v3.0 端到端环回集成测试：真实 HostRuntime + Channel 认证、房间同步与视频帧解码。"""

import copy
import os
import socket
import tempfile
import threading
import time
import unittest
from typing import Any

import numpy as np

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import handle_client, route_frame
from cooppeek.media.codec import VideoEncoder
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.framing import pack_video
from cooppeek.viewer.channel import Channel


class _E2EOwner:
    def __init__(self, creds: tuple[str, str, str] | None = None) -> None:
        self.cfg: dict[str, Any] = {}
        self.mainloop_ready = threading.Event()
        self.mainloop_ready.set()
        self.creds = creds
        self.frame_ev = threading.Event()
        self.room_ev = threading.Event()
        self.status_ev = threading.Event()

    def post_ui(self, fn: Any) -> None:
        fn()

    def enqueue_cred_request(self, channel: Any, done: threading.Event, box: dict[str, Any]) -> None:
        if self.creds is None:
            box["result"] = None
        else:
            box["result"] = {"value": self.creds}
        done.set()

    def notify_frame(self, channel: Any) -> None:
        self.frame_ev.set()

    def notify_status(self, channel: Any) -> None:
        self.status_ev.set()

    def notify_room_changed(self, channel: Any) -> None:
        self.room_ev.set()

    def show_panel_status(self, msg: str, error: bool = False) -> None:
        pass

    def ask_share_invite(self, channel: Any, requester: str) -> None:
        pass

    def save_channels(self) -> None:
        pass


class TestE2EV3Loopback(unittest.TestCase):
    def test_auth_room_state_and_video_decode_roundtrip(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        ok_reg, msg_reg = store.register("hero", "secret99")
        self.assertTrue(ok_reg, msg_reg)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = True
        cfg["host"]["auth"]["allow_register"] = "closed"
        cfg["host"]["room_name"] = "测试小队"
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        self.addCleanup(srv.close)
        srv.settimeout(0.5)
        port = srv.getsockname()[1]

        stop_accept = threading.Event()

        def _accept_once() -> None:
            while not stop_accept.is_set():
                try:
                    cli, addr = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                threading.Thread(
                    target=handle_client,
                    args=(cli, addr, rt),
                    daemon=True,
                ).start()
                break

        accept_th = threading.Thread(target=_accept_once, daemon=True)
        accept_th.start()
        self.addCleanup(stop_accept.set)

        owner = _E2EOwner(creds=("login", "hero", "secret99"))
        ch = Channel("本地测试", "127.0.0.1:%d" % port, owner=owner, auto_start=True)
        self.addCleanup(ch.stop)

        # 等待认证通过并收到 ROOM_STATE
        self.assertTrue(owner.room_ev.wait(timeout=5.0), "未在 5 秒内收到 ROOM_STATE")
        self.assertEqual(ch.room_name, "测试小队")
        self.assertEqual(ch.status, "receiving")
        self.assertIsNotNone(ch.auth)

        # 用真实 H.264 编码器编出一帧彩色关键帧并通过 route_frame 投递给观看端
        enc = VideoEncoder(160, 90, fps=30, bitrate=600_000, encoder_sel="libx264")
        self.addCleanup(enc.close)
        img = np.zeros((90, 160, 3), dtype=np.uint8)
        img[:, :, 2] = 220  # 红色通道高亮
        deadline = time.monotonic() + 3.0
        seq = 1
        while not owner.frame_ev.is_set() and time.monotonic() < deadline:
            res = enc.encode(img, force_key=(seq == 1))
            if res is not None:
                raw, is_key, _ms, out_ts = res
                framed = pack_video(raw, ts=out_ts, keyframe=is_key, codec=enc.codec_id, seq=seq)
                seq += 1
                route_frame(rt, "local", framed, is_key=is_key)
            if owner.frame_ev.wait(timeout=0.15):
                break

        self.assertTrue(owner.frame_ev.is_set(), "观看端未收到解码帧回调")
        fid, decoded = ch.get_frame()
        self.assertIsNotNone(decoded)
        assert decoded is not None
        self.assertEqual(decoded.shape, (90, 160, 3))
        self.assertGreater(fid, 0)
        # 确认红色通道均值显著高于蓝绿通道（无色彩通道反转）
        self.assertGreater(float(decoded[:, :, 2].mean()), float(decoded[:, :, 0].mean()) + 80.0)


if __name__ == "__main__":
    unittest.main()
