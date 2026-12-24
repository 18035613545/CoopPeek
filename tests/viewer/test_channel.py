# -*- coding: utf-8 -*-
"""Channel 状态统计、延迟分位数、积压重同步与控制指令处理测试。"""

import json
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
from cooppeek.host.server import handle_client
from cooppeek.protocol.auth import AccountStore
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

    def test_interactive_auth_closes_probe_socket_before_prompt_and_reconnects(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        ok_reg, msg_reg = store.register("alice", "secret42")
        self.assertTrue(ok_reg, msg_reg)

        cfg = dict(DEFAULT_CONFIG)
        cfg["host"] = dict(DEFAULT_CONFIG["host"])
        cfg["host"]["auth"] = {"enabled": True, "allow_register": "closed"}
        rt = HostRuntime(cfg, accounts=store)
        self.addCleanup(rt.shutdown)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        self.addCleanup(srv.close)
        srv.settimeout(0.2)
        port = srv.getsockname()[1]

        stop_accept = threading.Event()
        accepted_count = 0

        def _accept_all() -> None:
            nonlocal accepted_count
            while not stop_accept.is_set():
                try:
                    cli, addr = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                accepted_count += 1
                threading.Thread(target=handle_client, args=(cli, addr, rt), daemon=True).start()

        accept_th = threading.Thread(target=_accept_all, daemon=True)
        accept_th.start()
        self.addCleanup(stop_accept.set)

        pending_during_prompt: list[int] = []

        class _PromptOwner(_FakeOwner):
            def __init__(self) -> None:
                super().__init__()
                self.mainloop_ready = threading.Event()
                self.mainloop_ready.set()

            def enqueue_cred_request(self, channel: Any, done: threading.Event, box: dict[str, Any]) -> None:
                # 弹窗期间探测连接应已关闭，服务端 pending 槽位回到 0
                deadline = time.monotonic() + 2.0
                while rt._pending_count > 0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                pending_during_prompt.append(rt._pending_count)
                box["result"] = {"value": ("login", "alice", "secret42")}
                done.set()

        owner = _PromptOwner()
        ch = Channel("交互认证", "127.0.0.1:%d" % port, owner=owner, auto_start=False)
        first_sock = ch._open_and_handshake("127.0.0.1", port)
        authed_sock = ch._authenticate(first_sock, "127.0.0.1", port)
        self.assertIsNotNone(authed_sock)
        assert authed_sock is not None
        self.addCleanup(authed_sock.close)

        self.assertEqual(pending_during_prompt, [0])
        self.assertEqual(first_sock.fileno(), -1)
        self.assertIsNot(authed_sock, first_sock)
        self.assertEqual(accepted_count, 2)

        # 已有保存凭据时，非交互登录直接发送 CHAL，不再先走 PROBE 重连
        ch2 = Channel("自动认证", "127.0.0.1:%d" % port, owner=owner, auto_start=False)
        ch2.username = "alice"
        ch2._password = "secret42"
        direct_sock = ch2._open_and_handshake("127.0.0.1", port)
        authed_direct = ch2._authenticate(direct_sock, "127.0.0.1", port)
        self.assertIs(authed_direct, direct_sock)
        direct_sock.close()
        self.assertEqual(accepted_count, 3)


if __name__ == "__main__":
    unittest.main()
