# -*- coding: utf-8 -*-
"""Channel 状态统计、延迟分位数、积压重同步与控制指令处理测试。"""

import copy
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

import cv2
import numpy as np

from cooppeek.core.constants import CODEC_H264, DEFAULT_CONFIG, MAX_USERNAME_LEN, VIDEO_FLAG_KEY
from cooppeek.host.runtime import HostRuntime
from cooppeek.host.server import handle_client
from cooppeek.media.codec import VideoDecoder, VideoEncoder
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.framing import (
    VideoPacket,
    pack_frame,
    pack_video,
    recv_msg,
    send_msg,
    server_handshake,
)
from cooppeek.protocol.messages import Act, RoomMember, RoomState
from cooppeek.protocol.tls import (
    build_server_ssl_context,
    ensure_host_certificate,
    wrap_server_socket,
)
from cooppeek.viewer.channel import _SHARE_INVITE_COOLDOWN_S, Channel
from cooppeek.viewer.controller import ViewerController


class _FakeOwner:
    def __init__(self) -> None:
        self.cfg: dict[str, Any] = {}
        self.mainloop_ready = threading.Event()
        self.mainloop_ready.set()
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

    def enqueue_cred_request(
        self, channel: Any, done: threading.Event, box: dict[str, Any]
    ) -> None:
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
        ch._handle_ctrl(
            json.dumps({"action": Act.WATCH_REJECT.value, "source": "peer:9"}).encode("utf-8")
        )
        self.assertEqual(ch.watch_source, "local")
        self.assertTrue(any(err for _msg, err in owner.panel_msgs))

        # 3) SHARE_INVITE 触发 UI 提示回调
        ch._handle_ctrl(
            json.dumps({"action": Act.SHARE_INVITE.value, "from": "队长"}).encode("utf-8")
        )
        self.assertEqual(len(owner.invites), 1)
        self.assertEqual(owner.invites[0][1], "队长")

    def test_sharer_members_property(self) -> None:
        ch = Channel("成员筛选", "127.0.0.1:5700", auto_start=False)
        ch.room_state = RoomState(
            room_name="R",
            self_id="viewer:3",
            members=[
                RoomMember(
                    id="peer:2",
                    name="队友A",
                    addr="1.2.3.4",
                    sharing=True,
                    watching="local",
                    stale=False,
                ),
                RoomMember(
                    id="viewer:3",
                    name="队友B",
                    addr="1.2.3.5",
                    sharing=False,
                    watching="local",
                    stale=False,
                    is_self=True,
                ),
            ],
        )
        self.assertEqual([m.id for m in ch.sharer_members], ["peer:2"])

    def test_disconnect_clears_room_state_resets_watch_source_and_notifies_room(self) -> None:
        owner = _FakeOwner()
        ch = Channel("断线清理", "127.0.0.1:5700", owner=owner, auto_start=False)
        ch.room_state = RoomState(
            room_name="开黑房",
            self_id="peer:self",
            members=[
                RoomMember(
                    id="peer:2",
                    name="队友A",
                    addr="10.0.0.2",
                    sharing=True,
                    watching="local",
                    stale=False,
                ),
            ],
        )
        ch.watch_source = "peer:2"
        ch.multiview = True
        ch._running = True

        def _fail_connect(_host: str, _port: int) -> socket.socket:
            ch._running = False
            raise OSError("simulated disconnect")

        with patch.object(ch, "_open_and_handshake", side_effect=_fail_connect):
            ch._receiver_loop()

        self.assertEqual(ch.status, "disconnected")
        self.assertIsNone(ch.room_state)
        self.assertEqual(ch.room_members, [])
        self.assertEqual(ch.watch_source, "local")
        self.assertFalse(ch.multiview)
        self.assertIn(ch, owner.rooms)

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

            def enqueue_cred_request(
                self, channel: Any, done: threading.Event, box: dict[str, Any]
            ) -> None:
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

    def test_decode_video_batch_converts_only_final_frame(self) -> None:
        enc = VideoEncoder(160, 96, fps=30, bitrate=600_000, keyint=30, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")

        owner = _FakeOwner()
        ch = Channel("批解码", "127.0.0.1:5700", owner=owner, auto_start=False)
        self.addCleanup(ch.stop)
        if not ch._decoder.available:
            self.skipTest("PyAV 解码器不可用")

        batch: list[VideoPacket] = []
        ref_dec = VideoDecoder(CODEC_H264)
        self.addCleanup(ref_dec.close)
        expected_last = None
        for idx in range(4):
            img = np.zeros((96, 160, 3), dtype=np.uint8)
            img[10:70, 15 + idx * 20 : 55 + idx * 20] = (50 + idx * 40, 140, 210)
            res = enc.encode(img, raw_ts=5000 + idx * 33_333, force_key=(idx == 0))
            self.assertIsNotNone(res)
            assert res is not None
            nal, is_key, _ms, ts = res
            batch.append(
                VideoPacket(
                    ts=ts,
                    seq=idx + 1,
                    codec=CODEC_H264,
                    flags=VIDEO_FLAG_KEY if is_key else 0,
                    nal=nal,
                )
            )
            decoded = ref_dec.decode(nal)
            if decoded:
                expected_last = decoded[-1]
        self.assertIsNotNone(expected_last)
        assert expected_last is not None

        client_sock, server_sock = socket.socketpair()
        self.addCleanup(client_sock.close)
        self.addCleanup(server_sock.close)

        with patch.object(
            VideoDecoder, "frame_to_bgr", wraps=VideoDecoder.frame_to_bgr
        ) as spy_conv:
            ch._decode_video_batch(client_sock, batch)
            self.assertEqual(spy_conv.call_count, 1)

        self.assertEqual(ch._decoder.decoded_frames, 4)
        self.assertEqual(len(owner.frames), 1)
        _fid, got = ch.get_frame()
        self.assertIsNotNone(got)
        assert got is not None
        self.assertTrue(got.flags["C_CONTIGUOUS"])
        self.assertTrue(np.array_equal(got, expected_last))

    def test_set_active_resets_decoder_and_requests_keyframe(self) -> None:
        ch = Channel("激活切换", "127.0.0.1:5700", auto_start=False, active=False)
        self.addCleanup(ch.stop)
        client_sock, server_sock = socket.socketpair()
        self.addCleanup(client_sock.close)
        self.addCleanup(server_sock.close)
        server_sock.settimeout(2.0)

        ch._active_sock = client_sock
        ch._got_key = True
        ch._resync = True
        ch._resync_at = time.monotonic()
        gen_before = ch._gen

        with patch.object(ch._decoder, "reset", wraps=ch._decoder.reset) as spy_reset:
            ch.set_active(True)
            self.assertTrue(ch.is_active)
            self.assertEqual(ch._gen, gen_before + 1)
            self.assertFalse(ch._got_key)
            self.assertFalse(ch._resync)
            self.assertEqual(spy_reset.call_count, 1)

            msg_watch = recv_msg(server_sock, deadline=time.monotonic() + 2.0)
            self.assertEqual(msg_watch, {"action": Act.WATCH.value, "source": "local"})
            msg_key = recv_msg(server_sock, deadline=time.monotonic() + 2.0)
            self.assertEqual(msg_key.get("action"), Act.REQ_KEYFRAME)

            # 重复激活应为无操作，不重复 reset 或请求关键帧
            ch.set_active(True)
            self.assertEqual(spy_reset.call_count, 1)

        # 停用应清除 _resync、递增 _gen 并下发待机 WATCH("none")
        ch._resync = True
        gen_active = ch._gen
        ch.set_active(False)
        self.assertFalse(ch.is_active)
        self.assertFalse(ch._resync)
        self.assertEqual(ch._gen, gen_active + 1)
        msg_standby = recv_msg(server_sock, deadline=time.monotonic() + 2.0)
        self.assertEqual(msg_standby, {"action": Act.WATCH.value, "source": "none"})

    def test_inactive_channel_skips_decode_and_processes_ctrl(self) -> None:
        owner = _FakeOwner()
        owner.cfg = {
            "viewer": {
                "ping_interval_s": 0.2,
                "feedback_interval_s": 0.2,
                "net": {"read_idle_s": 5.0},
            }
        }
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        # 构造一条真实 JPEG 和一条视频包
        img = np.zeros((32, 48, 3), dtype=np.uint8)
        ok_jpg, jpg_buf = cv2.imencode(".jpg", img)
        self.assertTrue(ok_jpg)
        now_us = time.time_ns() // 1000
        vid_packet = pack_video(
            b"\x00\x00\x00\x01\x65\x88",
            ts=now_us,
            keyframe=True,
            codec=CODEC_H264,
            seq=1,
        )
        jpg_packet = pack_frame(jpg_buf.tobytes(), ts=now_us)

        received_actions: list[str] = []
        server_done = threading.Event()
        cert_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cert_tmp.cleanup)
        cert_path, key_path, cert_fp = ensure_host_certificate(cert_tmp.name)
        srv_ssl_ctx = build_server_ssl_context(cert_path, key_path)

        def _fake_host() -> None:
            raw_conn, _ = srv.accept()
            conn: socket.socket = raw_conn
            try:
                conn = wrap_server_socket(raw_conn, srv_ssl_ctx, timeout=3.0)
                conn.settimeout(3.0)
                server_handshake(conn, deadline=time.monotonic() + 3.0)
                probe = recv_msg(conn, deadline=time.monotonic() + 3.0)
                received_actions.append(str(probe.get("action") or ""))
                send_msg(conn, {"ok": True})

                # 发送视频包 + JPEG 包 + 控制消息（PONG / ROOM_STATE / SHARE_INVITE）
                conn.sendall(vid_packet)
                conn.sendall(jpg_packet)
                send_msg(conn, {"action": Act.PONG.value, "t": time.time_ns() - 12_000_000})
                send_msg(
                    conn,
                    {
                        "action": Act.ROOM_STATE.value,
                        "room_name": "后台房间",
                        "self_id": "viewer:1",
                        "members": [
                            {"id": "viewer:1", "name": "我", "sharing": False, "watching": "local"},
                        ],
                    },
                )
                send_msg(conn, {"action": Act.SHARE_INVITE.value, "from": "队友甲"})

                # 收集客户端在后台期间发出的控制消息（应含 CAP_PROBE / PING，不含 FEEDBACK）
                end = time.monotonic() + 0.6
                conn.settimeout(0.15)
                while time.monotonic() < end and not server_done.is_set():
                    try:
                        m = recv_msg(conn, deadline=time.monotonic() + 0.15)
                        received_actions.append(str(m.get("action") or ""))
                    except (TimeoutError, OSError):
                        continue
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        th = threading.Thread(target=_fake_host, daemon=True)
        th.start()

        with (
            patch.object(Channel, "_decode_video_batch", autospec=True) as spy_vdec,
            patch("cooppeek.viewer.channel.cv2.imdecode", wraps=cv2.imdecode) as spy_jpeg,
        ):
            ch = Channel(
                "后台频道",
                "127.0.0.1:%d" % port,
                cert_fp=cert_fp,
                owner=owner,
                auto_start=True,
                active=False,
            )
            self.addCleanup(ch.stop)

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if ch.room_name == "后台房间" and owner.invites and ch.round_trip_ms > 0.0:
                    break
                time.sleep(0.02)

            # 再等待一小段时间确保 ping 循环走过一次 _maybe_send_feedback
            time.sleep(0.3)
            server_done.set()
            th.join(timeout=2.0)

            self.assertEqual(ch.status, "receiving")
            self.assertEqual(spy_vdec.call_count, 0)
            self.assertEqual(spy_jpeg.call_count, 0)
            self.assertEqual(len(owner.frames), 0)
            self.assertIsNone(ch.get_frame()[1])
            self.assertEqual(ch.room_name, "后台房间")
            self.assertGreater(ch.round_trip_ms, 0.0)
            self.assertEqual(len(owner.invites), 1)
            self.assertEqual(owner.invites[0][1], "队友甲")
            self.assertNotIn(Act.FEEDBACK.value, received_actions)
            self.assertIn(Act.CAP_PROBE.value, received_actions)

        # 顺带确认 _maybe_send_feedback 在非激活时直接跳过发送
        c_sock, s_sock = socket.socketpair()
        self.addCleanup(c_sock.close)
        self.addCleanup(s_sock.close)
        s_sock.settimeout(0.2)
        ch_fb = Channel("反馈门控", "127.0.0.1:5700", owner=owner, auto_start=False, active=False)
        self.addCleanup(ch_fb.stop)
        ch_fb._fb_sent_at = 0.0
        ch_fb._maybe_send_feedback(c_sock)
        with self.assertRaises(TimeoutError):
            recv_msg(s_sock, deadline=time.monotonic() + 0.1)

        ch_fb.set_active(True)
        ch_fb._maybe_send_feedback(c_sock)
        fb_msg = recv_msg(s_sock, deadline=time.monotonic() + 1.0)
        self.assertEqual(fb_msg.get("action"), Act.FEEDBACK)

    def test_viewer_ctrl_does_not_block_behind_congested_share_video_and_records_ping_on_wire(
        self,
    ) -> None:
        from cooppeek.core.constants import MSG_CTRL, MSG_VIDEO
        from cooppeek.media.share import ScreenShareSession
        from cooppeek.protocol.framing import RecvBuffer

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cli.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        cli.connect(("127.0.0.1", port))
        acc, _ = srv.accept()
        srv.close()
        acc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        acc.settimeout(5.0)
        self.addCleanup(cli.close)
        self.addCleanup(acc.close)

        video_in_flight = threading.Event()
        release_video = threading.Event()
        self.addCleanup(release_video.set)

        class _GateSock:
            """在首次共享视频 sendall 处确定性模拟背压，同时统计超时调用并走真实 TCP socket。"""

            def __init__(self, inner: socket.socket) -> None:
                self._inner = inner
                self._gated = False
                self.get_calls = 0
                self.set_calls = 0

            def gettimeout(self) -> float | None:
                self.get_calls += 1
                return self._inner.gettimeout()

            def settimeout(self, t: float | None) -> None:
                self.set_calls += 1
                self._inner.settimeout(t)

            def sendall(self, data: bytes) -> None:
                if not self._gated:
                    self._gated = True
                    video_in_flight.set()
                    release_video.wait(timeout=5.0)
                self._inner.sendall(data)

            def close(self) -> None:
                self._inner.close()

        gate_sock = _GateSock(cli)

        ch = Channel("共享拥塞测试", "127.0.0.1:%d" % port, auto_start=False)
        self.addCleanup(ch.stop)
        ch._active_sock = gate_sock  # type: ignore[assignment]
        ch._start_sender(gate_sock, send_timeout=5.0)  # type: ignore[arg-type]
        sender_th = ch._sender_thread
        self.assertIsNotNone(sender_th)

        sess = ScreenShareSession(
            gate_sock,
            None,
            {},
            ch.name,
            send_fn=lambda data: ch._enqueue_video(gate_sock, data),  # type: ignore[arg-type]
        )

        # 用 256 KiB 跨分片视频帧触发首次 sendall 阻塞（避免 Windows 小缓冲 Nagle+Delayed-ACK stalls）
        big_payload = bytes(range(256)) * 1024  # 256 KiB
        big_video = pack_video(big_payload, keyframe=True, seq=55)
        self.assertTrue(sess._send_msg(big_video))

        # 等待发送线程取出视频帧并进入阻塞 sendall
        self.assertTrue(video_in_flight.wait(timeout=2.0))

        # 拥塞期间发送 PING 与 REQ_KEYFRAME 必须立即入队返回（< 50ms），不等待视频 sendall
        ping_ts_ns = time.time_ns()
        t0 = time.perf_counter()
        ch._send_locked(
            gate_sock,  # type: ignore[arg-type]
            {"action": Act.PING.value, "t": ping_ts_ns},
            timeout=2.0,
            ping_ts_ns=ping_ts_ns,
        )
        ch._send_locked(
            gate_sock,  # type: ignore[arg-type]
            {"action": Act.REQ_KEYFRAME.value, "t": 1},
            timeout=2.0,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0, "观看端控制发送在共享视频背压下耗时 %.2f ms" % elapsed_ms)

        # PING 尚在控制队列等待写出时，不应提前写入 _ping_sent，防止视频拥塞扭曲 RTT
        with ch._ping_lock:
            self.assertNotIn(ping_ts_ns, ch._ping_sent)

        # 放行视频帧并由对端排空真实 TCP 流，校验大视频帧 + PING + REQ_KEYFRAME 全部完整无损坏
        release_video.set()
        buf = RecvBuffer()
        got: list[tuple[int, bytes]] = []
        read_deadline = time.monotonic() + 5.0
        while len(got) < 3 and time.monotonic() < read_deadline:
            chunk = acc.recv(65536)
            self.assertTrue(chunk)
            buf.extend(chunk)
            while True:
                item = buf.pop()
                if item is None:
                    break
                kind, payload, _raw = item
                got.append((kind, bytes(payload)))

        self.assertEqual(len(got), 3)
        self.assertEqual(got[0][0], MSG_VIDEO)
        self.assertTrue(got[0][1].endswith(big_payload))
        self.assertEqual(got[1][0], MSG_CTRL)
        self.assertEqual(
            json.loads(got[1][1].decode("utf-8")), {"action": Act.PING.value, "t": ping_ts_ns}
        )
        self.assertEqual(got[2][0], MSG_CTRL)
        self.assertEqual(
            json.loads(got[2][1].decode("utf-8")), {"action": Act.REQ_KEYFRAME.value, "t": 1}
        )

        # PING 写出后 _ping_sent 应已记录实际发包时间戳，且发送线程零每帧超时切换
        with ch._ping_lock:
            self.assertIn(ping_ts_ns, ch._ping_sent)
        self.assertEqual(gate_sock.get_calls, 0)
        self.assertEqual(gate_sock.set_calls, 1)

        # 断开清理应干净停止并 join 发送线程
        ch._stop_sender(gate_sock, join=True)  # type: ignore[arg-type]
        assert sender_th is not None
        self.assertFalse(sender_th.is_alive())
        self.assertFalse(ch._sender_active)

    def test_share_invite_rate_limit_active_share_and_sanitization(self) -> None:
        owner = _FakeOwner()
        ch = Channel("节流测试", "127.0.0.1:5700", owner=owner, auto_start=False)

        # 1) 已开启共享时应直接忽略邀请
        ch.share_enabled = True
        ch._handle_ctrl(
            json.dumps({"action": Act.SHARE_INVITE.value, "from": "队友1"}).encode("utf-8")
        )
        self.assertEqual(owner.invites, [])

        # 2) 关闭共享后：去除不可打印控制字符、截断至 MAX_USERNAME_LEN，并在冷却窗口内丢弃突发邀请
        ch.share_enabled = False
        clock = [100.0]
        with patch("cooppeek.viewer.channel.time.monotonic", side_effect=lambda: clock[0]):
            ch._handle_ctrl(
                json.dumps(
                    {"action": Act.SHARE_INVITE.value, "from": "\x00\x1b" + "A" * 16384}
                ).encode("utf-8")
            )
            for i in range(10):
                clock[0] += 0.5
                ch._handle_ctrl(
                    json.dumps({"action": Act.SHARE_INVITE.value, "from": f"peer-{i}"}).encode(
                        "utf-8"
                    )
                )
            self.assertEqual(len(owner.invites), 1)
            self.assertEqual(len(owner.invites[0][1]), MAX_USERNAME_LEN)
            self.assertTrue(owner.invites[0][1].endswith("…"))
            self.assertTrue(all(c.isprintable() for c in owner.invites[0][1]))

            # 3) 超过冷却窗口后允许下一次邀请；空白/纯控制字符回退为默认「队友」
            clock[0] = 100.0 + _SHARE_INVITE_COOLDOWN_S + 0.1
            ch._handle_ctrl(
                json.dumps(
                    {
                        "action": Act.SHARE_INVITE.value,
                        "from": " \x00\x07\x1b\t\r\n ",
                        "from_addr": "\x01\x02  ",
                    }
                ).encode("utf-8")
            )
            self.assertEqual(len(owner.invites), 2)
            self.assertEqual(owner.invites[1][1], "队友")

    def test_share_invite_burst_throttled_over_loopback_tcp(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]

        cert_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cert_tmp.cleanup)
        cert_path, key_path, cert_fp = ensure_host_certificate(cert_tmp.name)
        srv_ssl_ctx = build_server_ssl_context(cert_path, key_path)
        all_sent = threading.Event()
        stop_srv = threading.Event()

        def _mock_host() -> None:
            raw_conn, _ = srv.accept()
            conn: socket.socket = raw_conn
            try:
                conn = wrap_server_socket(raw_conn, srv_ssl_ctx, timeout=3.0)
                conn.settimeout(3.0)
                server_handshake(conn, deadline=time.monotonic() + 3.0)
                recv_msg(conn, deadline=time.monotonic() + 3.0)
                send_msg(conn, {"ok": True})
                for i in range(20):
                    send_msg(conn, {"action": Act.SHARE_INVITE.value, "from": f"peer-{i}"})
                send_msg(conn, {"action": Act.SHARE_INVITE.value, "from": "A" * 16384})
                all_sent.set()
                stop_srv.wait(timeout=2.0)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        th = threading.Thread(target=_mock_host, daemon=True)
        th.start()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [
            {"name": "回环测压", "addr": "127.0.0.1:%d" % port, "cert_fp": cert_fp},
        ]
        ctrl = ViewerController(cfg, auto_start_channels=False)
        ctrl.mainloop_ready.set()
        self.addCleanup(ctrl.shutdown)

        received: list[str] = []
        ctrl.on_share_invite_hook = lambda _ch, req: received.append(req)
        ch = ctrl.channels[0]
        ch.start()

        self.assertTrue(all_sent.wait(timeout=3.0))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            ctrl.drain_ui_queue()
            if received:
                break
            time.sleep(0.02)
        # 再等待一小段时间并再次排空队列，确认突发后续帧均被丢弃
        time.sleep(0.15)
        ctrl.drain_ui_queue()
        stop_srv.set()
        th.join(timeout=2.0)

        self.assertEqual(len(received), 1)
        max_len = max((len(r) for r in received), default=0)
        self.assertLessEqual(max_len, MAX_USERNAME_LEN)

    def _start_tls_mock_host(
        self,
        handler: Any,
    ) -> tuple[int, str, threading.Thread]:
        """启动一个带强制 TLS 1.3 与 CP03 匿名鉴权的本地回环测试服务端。"""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]

        cert_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cert_tmp.cleanup)
        cert_path, key_path, cert_fp = ensure_host_certificate(cert_tmp.name)
        srv_ssl_ctx = build_server_ssl_context(cert_path, key_path)

        def _serve() -> None:
            raw_conn, _ = srv.accept()
            conn: socket.socket = raw_conn
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn = wrap_server_socket(raw_conn, srv_ssl_ctx, timeout=3.0)
                conn.settimeout(3.0)
                server_handshake(conn, deadline=time.monotonic() + 3.0)
                recv_msg(conn, deadline=time.monotonic() + 3.0)
                send_msg(conn, {"ok": True})
                handler(conn)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        th = threading.Thread(target=_serve, daemon=True)
        th.start()
        return port, cert_fp, th

    def test_tls13_video_burst_batches_20_frames_and_triggers_backlog(self) -> None:
        """20 条 4 KiB MSG_VIDEO TLS 1.3 突发帧应合并为 1 批、触发积压追新且仅转码一次。"""
        stop_srv = threading.Event()
        self.addCleanup(stop_srv.set)
        burst_ready = threading.Event()

        def _handler(conn: socket.socket) -> None:
            # 紧随认证通过包连续写出 20 条独立 TLS 1.3 记录，确保进入 message_pump 时已全部排队。
            now_us = time.time_ns() // 1000
            payload = b"V" * 4096
            for seq in range(1, 21):
                conn.sendall(
                    pack_video(
                        payload,
                        ts=now_us + seq * 1000,
                        keyframe=(seq == 1),
                        seq=seq,
                    )
                )
            burst_ready.set()
            stop_srv.wait(timeout=3.0)

        port, cert_fp, th = self._start_tls_mock_host(_handler)
        owner = _FakeOwner()
        ch = Channel(
            "TLS视频突发",
            "127.0.0.1:%d" % port,
            owner=owner,
            auto_start=False,
            cert_fp=cert_fp,
        )
        self.addCleanup(ch.stop)

        bgr_calls = 0
        decode_calls = 0
        batch_sizes: list[int] = []
        resync_after_check: list[bool] = []
        batch_done = threading.Event()

        class _StubDecoder:
            available = True
            needs_keyframe = False

            def set_codec(self, _codec: int) -> None:
                pass

            def reset(self) -> None:
                pass

            def close(self) -> None:
                pass

            def clear_needs_keyframe(self) -> None:
                self.needs_keyframe = False

            def decode(self, _nal: bytes, convert_to_bgr: bool = True) -> list[Any]:
                nonlocal decode_calls
                decode_calls += 1
                assert not convert_to_bgr
                return [object()]

            def frame_to_bgr(self, _frame: Any) -> Any:
                nonlocal bgr_calls
                bgr_calls += 1
                batch_done.set()
                return np.zeros((16, 16, 3), dtype=np.uint8)

        ch._decoder = _StubDecoder()  # type: ignore[assignment]
        orig_check = ch._check_backlog

        def _spy_check(sock: socket.socket, batch: list[VideoPacket]) -> None:
            batch_sizes.append(len(batch))
            orig_check(sock, batch)
            resync_after_check.append(ch._resync)

        ch._check_backlog = _spy_check  # type: ignore[method-assign]
        ch.start()

        self.assertTrue(burst_ready.wait(timeout=3.0))
        self.assertTrue(batch_done.wait(timeout=3.0))
        stop_srv.set()
        ch.stop()
        th.join(timeout=2.0)

        self.assertEqual(batch_sizes, [20])
        self.assertEqual(resync_after_check, [True])
        self.assertEqual(decode_calls, 20)
        self.assertEqual(bgr_calls, 1)

    def test_tls13_jpeg_burst_batches_20_frames_and_decodes_once(self) -> None:
        """20 条 4 KiB MSG_FRAME JPEG TLS 1.3 突发帧应合并为 1 批且仅调用 1 次 cv2.imdecode。"""
        img = np.full((64, 64, 3), 120, dtype=np.uint8)
        ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        self.assertTrue(ok)
        raw_jpg = enc.tobytes()
        # 填充尾部注释字节使单帧体积约 4 KiB，同时保持有效 JPEG 图像可被 cv2.imdecode 解码
        if len(raw_jpg) < 4096:
            raw_jpg = raw_jpg + b"\x00" * (4096 - len(raw_jpg))

        stop_srv = threading.Event()
        self.addCleanup(stop_srv.set)
        burst_ready = threading.Event()

        def _handler(conn: socket.socket) -> None:
            now_us = time.time_ns() // 1000
            for seq in range(1, 21):
                conn.sendall(pack_frame(raw_jpg, ts=now_us + seq * 1000))
            burst_ready.set()
            stop_srv.wait(timeout=3.0)

        port, cert_fp, th = self._start_tls_mock_host(_handler)
        owner = _FakeOwner()
        ch = Channel(
            "TLS-JPEG突发",
            "127.0.0.1:%d" % port,
            owner=owner,
            auto_start=False,
            cert_fp=cert_fp,
        )
        self.addCleanup(ch.stop)

        imdecode_calls = 0
        orig_imdecode = cv2.imdecode
        got_frame = threading.Event()

        def _counting_imdecode(buf: Any, flags: int) -> Any:
            nonlocal imdecode_calls
            imdecode_calls += 1
            out = orig_imdecode(buf, flags)
            got_frame.set()
            return out

        with patch("cooppeek.viewer.channel.cv2.imdecode", side_effect=_counting_imdecode):
            ch.start()
            self.assertTrue(burst_ready.wait(timeout=3.0))
            self.assertTrue(got_frame.wait(timeout=3.0))
            time.sleep(0.05)
            stop_srv.set()
            ch.stop()
            th.join(timeout=2.0)

        self.assertEqual(imdecode_calls, 1)

    def test_tls13_concurrent_send_and_receive_drain_stress(self) -> None:
        """接收端高频 TLS 1.3 排空突发期间，_sender_loop 并发写入不得因 BlockingIOError/SSLWantWriteError 断连。"""
        import select as _select

        from cooppeek.core.constants import MSG_CTRL, MSG_VIDEO
        from cooppeek.protocol.framing import RecvBuffer

        stop_srv = threading.Event()
        self.addCleanup(stop_srv.set)
        srv_done = threading.Event()
        srv_received_msgs = 0
        srv_errors: list[str] = []

        def _handler(conn: socket.socket) -> None:
            nonlocal srv_received_msgs
            # 同时收发：服务端连续发送 12 轮 20 帧突发，并并发读取观看端发来的控制帧与上行视频帧
            reader_stop = threading.Event()

            def _srv_reader() -> None:
                nonlocal srv_received_msgs
                rbuf = RecvBuffer()
                while not reader_stop.is_set() and not stop_srv.is_set():
                    try:
                        r, _, _ = _select.select([conn], [], [], 0.05)
                    except (OSError, ValueError):
                        break
                    if not r and getattr(conn, "pending", lambda: 0)() == 0:
                        continue
                    try:
                        chunk = conn.recv(65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    rbuf.extend(chunk)
                    while rbuf.pop() is not None:
                        srv_received_msgs += 1

            rth = threading.Thread(target=_srv_reader, daemon=True)
            rth.start()
            try:
                payload = b"X" * 4096
                seq = 1
                for _burst in range(12):
                    if stop_srv.is_set():
                        break
                    for _ in range(20):
                        conn.sendall(pack_video(payload, ts=seq, keyframe=(seq == 1), seq=seq))
                        seq += 1
                    time.sleep(0.005)
                srv_done.set()
                stop_srv.wait(timeout=2.0)
            except OSError as exc:
                srv_errors.append(repr(exc))
            finally:
                reader_stop.set()
                rth.join(timeout=1.0)

        port, cert_fp, th = self._start_tls_mock_host(_handler)
        owner = _FakeOwner()
        ch = Channel(
            "TLS并发压测",
            "127.0.0.1:%d" % port,
            owner=owner,
            auto_start=False,
            cert_fp=cert_fp,
        )
        self.addCleanup(ch.stop)

        received_frames = 0
        all_rx = threading.Event()

        def _noop_decode(_sock: socket.socket, batch: list[VideoPacket]) -> None:
            nonlocal received_frames
            received_frames += len(batch)
            if received_frames >= 240:
                all_rx.set()

        ch._decode_video_batch = _noop_decode  # type: ignore[method-assign]
        ch._check_backlog = lambda _sock, _batch: None  # type: ignore[method-assign]
        ch.start()

        # 等待建连进入 receiving，随后并发通过 _sender_loop 推送控制消息与 16 KiB 视频帧
        wait_deadline = time.monotonic() + 3.0
        while ch.status != "receiving" and time.monotonic() < wait_deadline:
            time.sleep(0.01)
        self.assertEqual(ch.status, "receiving")
        sock = ch._active_sock
        self.assertIsNotNone(sock)
        assert sock is not None

        upload_frame = pack_video(b"U" * 16384, keyframe=True, seq=1)
        send_errors: list[str] = []
        for i in range(40):
            try:
                ch._send_locked(sock, {"action": Act.PING.value, "t": i + 1})
                ch._enqueue_video(sock, upload_frame)
            except OSError as exc:
                send_errors.append(repr(exc))
                break
            time.sleep(0.002)

        self.assertTrue(srv_done.wait(timeout=4.0))
        self.assertTrue(all_rx.wait(timeout=4.0))
        self.assertEqual(send_errors, [])
        self.assertEqual(srv_errors, [])
        self.assertEqual(ch.status, "receiving")
        self.assertTrue(ch._sender_active)

        stop_srv.set()
        ch.stop()
        th.join(timeout=2.0)

        self.assertGreaterEqual(received_frames, 240)
        self.assertGreaterEqual(srv_received_msgs, 20)
        _ = (MSG_CTRL, MSG_VIDEO)

    def test_standby_watch_preferred_source_restore_and_offline_fallback(self) -> None:
        owner = _FakeOwner()
        ch = Channel("切源待机", "127.0.0.1:5700", owner=owner, auto_start=False, active=True)
        self.addCleanup(ch.stop)
        client_sock, server_sock = socket.socketpair()
        self.addCleanup(client_sock.close)
        self.addCleanup(server_sock.close)
        server_sock.settimeout(1.0)
        ch._active_sock = client_sock
        ch.room_state = RoomState(
            room_name="测试房",
            self_id="viewer:1",
            members=[
                RoomMember(id="peer:2", name="队友2", sharing=True, watching="local"),
            ],
        )

        # 1) 激活态切换到 peer:2，随后停用：保留首选 watch_source="peer:2"，线上仅发 WATCH("none")
        self.assertTrue(ch.switch_source("peer:2"))
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0),
            {"action": Act.WATCH.value, "source": "peer:2"},
        )
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0).get("action"),
            Act.REQ_KEYFRAME,
        )

        ch.set_active(False)
        self.assertEqual(ch.watch_source, "peer:2")
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0),
            {"action": Act.WATCH.value, "source": "none"},
        )

        # 2) 重新激活时 peer:2 仍在线 -> 恢复 WATCH("peer:2") 并请求关键帧
        ch.set_active(True)
        self.assertEqual(ch.watch_source, "peer:2")
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0),
            {"action": Act.WATCH.value, "source": "peer:2"},
        )
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0).get("action"),
            Act.REQ_KEYFRAME,
        )

        # 3) 再次停用后，若 peer:2 离线，ROOM_STATE 仅更新本地首选源而不向服务端发 WATCH("local")
        ch.set_active(False)
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0),
            {"action": Act.WATCH.value, "source": "none"},
        )
        ch._handle_ctrl(
            json.dumps(
                {
                    "action": Act.ROOM_STATE.value,
                    "room_name": "测试房",
                    "self_id": "viewer:1",
                    "members": [
                        {"id": "viewer:1", "name": "我", "sharing": False, "watching": "none"},
                    ],
                }
            ).encode("utf-8")
        )
        self.assertEqual(ch.watch_source, "local")
        with self.assertRaises(TimeoutError):
            recv_msg(server_sock, deadline=time.monotonic() + 0.15)

        # 4) 重新激活时自动以 local 恢复订阅
        ch.set_active(True)
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0),
            {"action": Act.WATCH.value, "source": "local"},
        )
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0).get("action"),
            Act.REQ_KEYFRAME,
        )

        # 5) 即使 room_state 在重新激活瞬间显示 peer:3 已离线，set_active(True) 也会直接回退 local
        ch.set_active(False)
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0),
            {"action": Act.WATCH.value, "source": "none"},
        )
        ch.watch_source = "peer:3"
        ch.set_active(True)
        self.assertEqual(ch.watch_source, "local")
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0),
            {"action": Act.WATCH.value, "source": "local"},
        )
        self.assertEqual(
            recv_msg(server_sock, deadline=time.monotonic() + 1.0).get("action"),
            Act.REQ_KEYFRAME,
        )

    def test_legacy_host_watch_reject_none_suppressed_and_parse_video_skipped(self) -> None:
        owner = _FakeOwner()
        owner.cfg = {
            "viewer": {
                "ping_interval_s": 0.2,
                "feedback_interval_s": 0.2,
                "net": {"read_idle_s": 5.0},
            }
        }
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        cert_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cert_tmp.cleanup)
        cert_path, key_path, cert_fp = ensure_host_certificate(cert_tmp.name)
        srv_ssl_ctx = build_server_ssl_context(cert_path, key_path)

        received_msgs: list[dict[str, Any]] = []
        server_done = threading.Event()
        vid_packet = pack_video(
            b"\x00\x00\x00\x01\x65" + b"X" * 2048,
            ts=time.time_ns() // 1000,
            keyframe=True,
            codec=CODEC_H264,
            seq=1,
        )

        def _legacy_host() -> None:
            raw_conn, _ = srv.accept()
            conn: socket.socket = raw_conn
            try:
                conn = wrap_server_socket(raw_conn, srv_ssl_ctx, timeout=3.0)
                conn.settimeout(3.0)
                server_handshake(conn, deadline=time.monotonic() + 3.0)
                probe = recv_msg(conn, deadline=time.monotonic() + 3.0)
                received_msgs.append(probe)
                send_msg(conn, {"ok": True})

                # 模拟旧版共享端：收到 WATCH("none") 后回复 WATCH_REJECT 并继续推视频帧
                deadline = time.monotonic() + 2.0
                conn.settimeout(0.15)
                while time.monotonic() < deadline and not server_done.is_set():
                    try:
                        m = recv_msg(conn, deadline=time.monotonic() + 0.15)
                    except (TimeoutError, OSError):
                        continue
                    received_msgs.append(m)
                    if m.get("action") == Act.WATCH.value and m.get("source") == "none":
                        send_msg(
                            conn,
                            {
                                "action": Act.WATCH_REJECT.value,
                                "source": "none",
                                "reason": "invalid",
                            },
                        )
                        for _ in range(10):
                            conn.sendall(vid_packet)
                        send_msg(
                            conn,
                            {
                                "action": Act.ROOM_STATE.value,
                                "room_name": "旧版房",
                                "self_id": "viewer:1",
                                "members": [
                                    {
                                        "id": "viewer:1",
                                        "name": "我",
                                        "sharing": False,
                                        "watching": "local",
                                    }
                                ],
                            },
                        )
                        break
                server_done.wait(timeout=1.0)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        th = threading.Thread(target=_legacy_host, daemon=True)
        th.start()

        with patch("cooppeek.protocol.framing.parse_video") as spy_parse_video:
            ch = Channel(
                "旧版兼容",
                "127.0.0.1:%d" % port,
                cert_fp=cert_fp,
                owner=owner,
                auto_start=True,
                active=False,
            )
            self.addCleanup(ch.stop)

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and ch.room_name != "旧版房":
                time.sleep(0.02)
            got_room_name = ch.room_name
            got_frame = ch.get_frame()[1]

            server_done.set()
            th.join(timeout=2.0)

            self.assertEqual(got_room_name, "旧版房")
            self.assertEqual(spy_parse_video.call_count, 0)
            self.assertEqual(owner.panel_msgs, [])
            self.assertIn({"action": Act.WATCH.value, "source": "none"}, received_msgs)
            self.assertIsNone(got_frame)

    def test_inactive_connect_and_resume_with_real_host_runtime(self) -> None:
        from cooppeek.host.server import route_frame

        enc = VideoEncoder(160, 96, fps=30, bitrate=600_000, keyint=30, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"] = {"enabled": False}
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv.settimeout(0.2)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        stop_accept = threading.Event()
        self.addCleanup(stop_accept.set)

        def _accept_loop() -> None:
            while not stop_accept.is_set():
                try:
                    cli, addr = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                threading.Thread(target=handle_client, args=(cli, addr, rt), daemon=True).start()

        threading.Thread(target=_accept_loop, daemon=True).start()

        owner = _FakeOwner()
        owner.cfg = {
            "viewer": {
                "ping_interval_s": 0.2,
                "feedback_interval_s": 0.5,
                "net": {"read_idle_s": 5.0},
            }
        }
        ch = Channel(
            "待机集成",
            "127.0.0.1:%d" % port,
            cert_fp=rt.get_cert_fingerprint(),
            owner=owner,
            auto_start=True,
            active=False,
        )
        self.addCleanup(ch.stop)

        # 1) 待机建连后：服务端 watch_source 变为 "none" 且 local_demand_evt 保持未置位
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with rt.clients_lock:
                infos = list(rt.clients.values())
            if infos and infos[0].watch_source == "none":
                break
            time.sleep(0.02)
        with rt.clients_lock:
            infos = list(rt.clients.values())
        self.assertEqual(len(infos), 1)
        self.assertEqual(infos[0].watch_source, "none")
        self.assertFalse(rt.local_demand_evt.is_set())

        # 2) 待机期间 route_frame 投递数为 0
        img = np.zeros((96, 160, 3), dtype=np.uint8)
        img[:, :, 2] = 200
        res1 = enc.encode(img, raw_ts=time.time_ns() // 1000, force_key=True)
        self.assertIsNotNone(res1)
        assert res1 is not None
        nal, is_key, _ms, ts1 = res1
        pkt = pack_video(nal, ts=ts1, keyframe=is_key, codec=CODEC_H264, seq=1)
        self.assertEqual(route_frame(rt, "local", pkt, is_key=True), 0)

        # 3) 激活频道：无需重连 TLS，恢复 local 订阅、置位 local_demand_evt 并解出实时画面
        ch.set_active(True)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if infos[0].watch_source == "local" and rt.local_demand_evt.is_set():
                break
            time.sleep(0.02)
        self.assertEqual(infos[0].watch_source, "local")
        self.assertTrue(rt.local_demand_evt.is_set())

        res2 = enc.encode(img, raw_ts=time.time_ns() // 1000, force_key=True)
        self.assertIsNotNone(res2)
        assert res2 is not None
        nal2, is_key2, _ms2, ts2 = res2
        pkt2 = pack_video(nal2, ts=ts2, keyframe=is_key2, codec=CODEC_H264, seq=2)
        self.assertEqual(route_frame(rt, "local", pkt2, is_key=True), 1)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and ch.get_frame()[1] is None:
            time.sleep(0.02)
        self.assertIsNotNone(ch.get_frame()[1])

        # 4) 再次切回待机：服务端回到 "none" 且 local_demand_evt 清除
        ch.set_active(False)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if infos[0].watch_source == "none" and not rt.local_demand_evt.is_set():
                break
            time.sleep(0.02)
        self.assertEqual(infos[0].watch_source, "none")
        self.assertFalse(rt.local_demand_evt.is_set())

    def test_receiving_kick_stops_auto_reconnect_clears_media_stops_share_and_reconnects_manually(
        self,
    ) -> None:
        owner = _FakeOwner()
        owner.cfg = {
            "viewer": {
                "ping_interval_s": 0.5,
                "feedback_interval_s": 0.5,
                "net": {"read_idle_s": 5.0},
                "reconnect": {"base_s": 0.05, "max_s": 0.2, "factor": 2.0},
            }
        }
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        cert_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cert_tmp.cleanup)
        cert_path, key_path, cert_fp = ensure_host_certificate(cert_tmp.name)
        srv_ssl_ctx = build_server_ssl_context(cert_path, key_path)

        img = np.full((32, 48, 3), 120, dtype=np.uint8)
        ok_jpg, jpg_buf = cv2.imencode(".jpg", img)
        self.assertTrue(ok_jpg)
        jpg_packet = pack_frame(jpg_buf.tobytes(), ts=time.time_ns() // 1000)

        conn_count = 0
        send_kick_evt = threading.Event()
        second_connected = threading.Event()
        stop_srv = threading.Event()

        def _fake_host() -> None:
            nonlocal conn_count
            srv.settimeout(0.2)
            while not stop_srv.is_set():
                try:
                    raw_conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                conn_count += 1
                idx = conn_count
                conn: socket.socket = raw_conn
                try:
                    conn = wrap_server_socket(raw_conn, srv_ssl_ctx, timeout=3.0)
                    conn.settimeout(3.0)
                    server_handshake(conn, deadline=time.monotonic() + 3.0)
                    _ = recv_msg(conn, deadline=time.monotonic() + 3.0)
                    send_msg(conn, {"ok": True})
                    conn.sendall(jpg_packet)
                    if idx == 1:
                        send_kick_evt.wait(timeout=3.0)
                        send_msg(
                            conn,
                            {
                                "action": Act.KICK.value,
                                "code": "kicked",
                                "reason": "你已被房主移出\r\n恶意换行\x07" + ("X" * 260),
                            },
                        )
                        try:
                            conn.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        # 排空客户端连接初始化发来的 CAP_PROBE / REQ_KEYFRAME 并等待其收到 KICK 后关闭，
                        # 避免 Windows 上接收缓冲存在未读数据时 close() 发送 TCP RST 抢先打断客户端读取 KICK。
                        drain_end = time.monotonic() + 2.0
                        conn.settimeout(0.1)
                        while not stop_srv.is_set() and time.monotonic() < drain_end:
                            try:
                                chunk = conn.recv(4096)
                                if not chunk:
                                    break
                            except TimeoutError:
                                continue
                            except OSError:
                                break
                    else:
                        second_connected.set()
                        end = time.monotonic() + 2.0
                        while not stop_srv.is_set() and time.monotonic() < end:
                            time.sleep(0.05)
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        th = threading.Thread(target=_fake_host, daemon=True)
        th.start()
        self.addCleanup(stop_srv.set)

        ch = Channel(
            "踢出测试房",
            "127.0.0.1:%d" % port,
            cert_fp=cert_fp,
            owner=owner,
            auto_start=True,
            active=True,
        )
        self.addCleanup(ch.stop)

        deadline = time.monotonic() + 3.0
        while (
            ch.status != "receiving" or ch.get_frame()[1] is None
        ) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(ch.status, "receiving")
        self.assertIsNotNone(ch.get_frame()[1])

        share_stopped = threading.Event()

        class _FakeShare:
            alive = True

            def signal_stop(self) -> None:
                self.alive = False

            def stop(self) -> None:
                self.alive = False
                share_stopped.set()

        ch.share_enabled = True
        ch._share = _FakeShare()  # type: ignore[assignment]

        # 触发服务端发送 Act.KICK
        send_kick_evt.set()
        deadline = time.monotonic() + 3.0
        while ch.status != "kicked" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(ch.status, "kicked")
        self.assertTrue(share_stopped.wait(timeout=2.0))
        self.assertFalse(ch.share_enabled)
        self.assertIsNone(ch.get_frame()[1])

        snap = ch.snapshot()
        self.assertTrue(snap.kicked)
        self.assertEqual(snap.kick_code, "kicked")
        self.assertLessEqual(len(snap.kick_reason), 200)
        self.assertNotIn("\n", snap.kick_reason)
        self.assertNotIn("\r", snap.kick_reason)
        self.assertNotIn("\x07", snap.kick_reason)

        # 等待超过多个退避周期，确认接收线程已退出且绝不自动重连
        time.sleep(0.35)
        self.assertIsNone(ch._recv_thread)
        self.assertEqual(conn_count, 1)

        # 用户手动点击重新连接后恢复连接
        ch.reconnect()
        self.assertTrue(second_connected.wait(timeout=3.0))
        deadline = time.monotonic() + 3.0
        while ch.status != "receiving" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(ch.status, "receiving")
        self.assertFalse(ch.snapshot().kicked)
        self.assertEqual(ch.snapshot().kick_reason, "")

        stop_srv.set()
        ch.stop()
        th.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
