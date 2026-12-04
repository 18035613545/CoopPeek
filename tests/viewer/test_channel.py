# -*- coding: utf-8 -*-
"""Channel 状态统计、延迟分位数、积压重同步与控制指令处理测试。"""

import json
import threading
import time
import unittest
from typing import Any

import numpy as np

from cooppeek.protocol.messages import Act, RoomMember, RoomState
from cooppeek.viewer.channel import Channel


class _FakeOwner:
    def __init__(self) -> None:
        self.cfg: dict[str, Any] = {}
        self.ui_calls: list[Any] = []
        self.frames: list[Channel] = []
        self.statuses: list[Channel] = []
        self.rooms: list[Channel] = []
        self.panel_msgs: list[tuple[str, bool]] = []
        self.invites: list[tuple[Channel, str]] = []
        self.saved = 0

    def post_ui(self, fn: Any) -> None:
        self.ui_calls.append(fn)
        fn()

    def enqueue_cred_request(self, channel: Any, done: threading.Event, box: dict[str, Any]) -> None:
        box["result"] = None
        done.set()

    def notify_frame(self, channel: Any) -> None:
        self.frames.append(channel)

    def notify_status(self, channel: Any) -> None:
        self.statuses.append(channel)

    def notify_room_changed(self, channel: Any) -> None:
        self.rooms.append(channel)

    def show_panel_status(self, msg: str, error: bool = False) -> None:
        self.panel_msgs.append((msg, error))

    def ask_share_invite(self, channel: Any, requester: str) -> None:
        self.invites.append((channel, requester))

    def save_channels(self) -> None:
        self.saved += 1


class TestChannelUnit(unittest.TestCase):
    def test_store_frame_and_event_hooks(self) -> None:
        owner = _FakeOwner()
        ch = Channel("小队1", "127.0.0.1:5700", owner=owner, auto_start=False)
        ch.video_mode = True
        frame = np.zeros((32, 48, 3), dtype=np.uint8)
        frame[:, :, 1] = 200
        ch._store_frame(frame, time.time_ns() // 1000)

        fid, got = ch.get_frame()
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got.shape, (32, 48, 3))
        self.assertEqual(fid, 1)
        self.assertEqual(len(owner.frames), 1)
        self.assertEqual(ch.codec_label, "H.264")

    def test_latency_percentiles(self) -> None:
        ch = Channel("测延迟", "127.0.0.1:5700", auto_start=False)
        now = time.monotonic()
        with ch.lock:
            for ms in (10, 20, 30, 40, 50, 60, 70, 80, 90, 100):
                ch._latency_ring.append((now, ms * 1000))
        p50, p95, n = ch.latency_percentiles()
        self.assertEqual(n, 10)
        self.assertAlmostEqual(p50, 50.0, delta=0.1)
        self.assertAlmostEqual(p95, 100.0, delta=0.1)

    def test_handle_ctrl_room_state_and_watch_reject_and_share_invite(self) -> None:
        owner = _FakeOwner()
        ch = Channel("房间测试", "127.0.0.1:5700", owner=owner, auto_start=False)
        ch.watch_source = "peer:2"

        # 1) ROOM_STATE 同步成员，若正在观看的源已停播应自动切回 local
        ch._handle_ctrl(
            json.dumps(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "开黑房",
                    "self_id": "viewer:2",
                    "members": [
                        {"id": "viewer:2", "name": "二号位", "sharing": False, "watching": "local"},
                    ],
                }
            ).encode("utf-8")
        )
        self.assertEqual(ch.room_name, "开黑房")
        self.assertEqual(ch.watch_source, "local")
        self.assertEqual(len(owner.rooms), 1)

        # 2) WATCH_REJECT 对当前非 local 视角回滚并提示错误
        ch.watch_source = "peer:9"
        ch._handle_ctrl(json.dumps({"action": Act.WATCH_REJECT.value, "source": "peer:9"}).encode("utf-8"))
        self.assertEqual(ch.watch_source, "local")
        self.assertTrue(any(err for _msg, err in owner.panel_msgs))

        # 3) SHARE_INVITE 触发 UI 提示回调
        ch._handle_ctrl(json.dumps({"action": Act.SHARE_INVITE.value, "from": "队长"}).encode("utf-8"))
        self.assertEqual(len(owner.invites), 1)
        self.assertEqual(owner.invites[0][1], "队长")

    def test_sharer_members_property(self) -> None:
        ch = Channel("成员筛选", "127.0.0.1:5700", auto_start=False)
        ch.room_state = RoomState(
            room_name="R",
            self_id="viewer:3",
            members=[
                RoomMember(id="peer:2", name="队友A", addr="1.2.3.4", sharing=True, watching="local", stale=False),
                RoomMember(id="viewer:3", name="队友B", addr="1.2.3.5", sharing=False, watching="local", stale=False, is_self=True),
            ],
        )
        self.assertEqual([m.id for m in ch.sharer_members], ["peer:2"])


if __name__ == "__main__":
    unittest.main()
