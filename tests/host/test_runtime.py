# -*- coding: utf-8 -*-
"""HostRuntime 状态快照、合并广播、连接限额与采源热切换测试。"""

import copy
import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

from cooppeek.core.constants import DEFAULT_CONFIG, MSG_CTRL
from cooppeek.host.client import ClientInfo, client_sender_loop
from cooppeek.host.runtime import AuthRateLimiter, HostRuntime, RegistrationRateLimiter
from cooppeek.protocol import messages as protocol_messages
from cooppeek.protocol.framing import RecvBuffer, recv_msg
from cooppeek.protocol.messages import Act, parse_room_state


class TestHostRuntime(unittest.TestCase):
    def _make_runtime(self) -> HostRuntime:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["required"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        return rt

    def test_acquire_and_release_conn_limit(self) -> None:
        rt = self._make_runtime()
        rt.max_clients = 2
        self.assertTrue(rt.acquire_conn())
        self.assertTrue(rt.acquire_conn())
        self.assertFalse(rt.acquire_conn())
        self.assertEqual(rt.conn_count(), 2)
        rt.release_conn()
        self.assertEqual(rt.conn_count(), 1)
        self.assertTrue(rt.acquire_conn())

    def test_acquire_pending_enforces_per_ip_and_global_limits(self) -> None:
        rt = self._make_runtime()
        rt.max_pending_auth = 4
        rt.max_pending_auth_per_ip = 2

        # 同一来源 IP（含 IPv4-mapped IPv6 形式）最多占 2 个未认证槽位
        self.assertTrue(rt.acquire_pending(("10.0.0.1", 5001)))
        self.assertTrue(rt.acquire_pending(("::ffff:10.0.0.1", 5002)))
        self.assertFalse(rt.acquire_pending(("10.0.0.1", 5003)))
        self.assertEqual(rt._pending_count, 2)
        self.assertEqual(rt._pending_by_ip.get("10.0.0.1"), 2)

        # 其他来源 IP 仍可正常占用剩余全局槽位，直到全局上限 4
        self.assertTrue(rt.acquire_pending(("10.0.0.2", 5004)))
        self.assertTrue(rt.acquire_pending(("10.0.0.2", 5005)))
        self.assertFalse(rt.acquire_pending(("10.0.0.3", 5006)))
        self.assertEqual(rt._pending_count, 4)

        # 释放后按 IP 计数清零并可再次申请
        rt.release_pending(("10.0.0.1", 5001))
        rt.release_pending(("::ffff:10.0.0.1", 5002))
        self.assertNotIn("10.0.0.1", rt._pending_by_ip)
        self.assertTrue(rt.acquire_pending(("10.0.0.1", 5007)))
        self.assertEqual(rt._pending_count, 3)

    def test_register_and_unregister_sharer_falls_back_watchers(self) -> None:
        rt = self._make_runtime()
        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        for s in (s1, c1, s2, c2):
            self.addCleanup(s.close)

        info1 = ClientInfo(("127.0.0.1", 5001), username="alice")
        info1.viewer_id = "viewer:1"
        info2 = ClientInfo(("127.0.0.1", 5002), username="bob")
        info2.viewer_id = "viewer:2"
        with rt.clients_lock:
            rt.clients[s1] = info1
            rt.clients[s2] = info2

        with (
            patch.object(info1, "send_raw_sync", return_value=None),
            patch.object(info2, "send_raw_sync", return_value=None),
        ):
            sid = rt.register_sharer(info1)
            self.assertTrue(sid.startswith("peer:"))
            info2.watch_source = sid
            info2.need_key = False

            with rt.clients_lock:
                members = rt.build_members_locked()
            by_id = {m.id: m for m in members}
            self.assertIn(sid, by_id)
            self.assertTrue(by_id[sid].sharing)
            self.assertIn("viewer:2", by_id)

            # 下线共享者后，观看者立刻自动切回 local 并要求关键帧
            self.assertTrue(rt.unregister_sharer(info1))
            self.assertEqual(info2.watch_source, "local")
            self.assertTrue(info2.need_key)

    def test_get_sharer_index_lifecycle(self) -> None:
        rt = self._make_runtime()
        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        for s in (s1, c1, s2, c2):
            self.addCleanup(s.close)

        info1 = ClientInfo(("127.0.0.1", 5011), username="alice")
        info2 = ClientInfo(("127.0.0.1", 5012), username="bob")
        with rt.clients_lock:
            rt.clients[s1] = info1
            rt.clients[s2] = info2

        with (
            patch.object(info1, "send_raw_sync", return_value=None),
            patch.object(info2, "send_raw_sync", return_value=None),
        ):
            sid1 = rt.register_sharer(info1)
            self.assertEqual(rt.get_sharer(sid1), (s1, info1))
            self.assertIn(sid1, rt._sharers_by_id)

            # unregister_sharer 移除索引
            self.assertTrue(rt.unregister_sharer(info1))
            self.assertEqual(rt.get_sharer(sid1), (None, None))
            self.assertNotIn(sid1, rt._sharers_by_id)

            # drop_client 同样移除索引
            sid2 = rt.register_sharer(info2)
            self.assertEqual(rt.get_sharer(sid2), (s2, info2))
            self.assertTrue(rt.drop_client(s2, "断开"))
            self.assertEqual(rt.get_sharer(sid2), (None, None))
            self.assertNotIn(sid2, rt._sharers_by_id)

        # 未知 share_id 返回 (None, None)
        self.assertEqual(rt.get_sharer("peer:999"), (None, None))

        # 索引项与客户端记录不一致时自动驱逐陈旧索引并返回 (None, None)
        with rt.clients_lock:
            rt._sharers_by_id["peer:stale-mismatch"] = (s1, info1)
            rt._sharers_by_id["peer:stale-missing"] = (s2, info2)
        self.assertEqual(rt.get_sharer("peer:stale-mismatch"), (None, None))
        self.assertNotIn("peer:stale-mismatch", rt._sharers_by_id)
        self.assertEqual(rt.get_sharer("peer:stale-missing"), (None, None))
        self.assertNotIn("peer:stale-missing", rt._sharers_by_id)

    def test_broadcast_room_state_coalesces_concurrent_calls(self) -> None:
        rt = self._make_runtime()
        s1, c1 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(c1.close)
        info1 = ClientInfo(("127.0.0.1", 5003), username="charlie")
        info1.viewer_id = "viewer:3"
        with rt.clients_lock:
            rt.clients[s1] = info1

        sent: list[dict] = []

        def _fake_raw(_sock: socket.socket, frame: bytes, send_timeout: float = 2.0) -> None:
            buf = RecvBuffer()
            buf.extend(frame)
            item = buf.pop()
            self.assertIsNotNone(item)
            assert item is not None
            kind, payload, _raw = item
            self.assertEqual(kind, MSG_CTRL)
            sent.append(json.loads(bytes(payload).decode("utf-8")))

        with patch.object(info1, "send_raw_sync", side_effect=_fake_raw):
            threads = [threading.Thread(target=rt.broadcast_room_state) for _ in range(8)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=2.0)

        self.assertGreaterEqual(len(sent), 1)
        self.assertEqual(sent[-1]["action"], "room_state")
        self.assertEqual(sent[-1]["self_id"], "viewer:3")

    def test_broadcast_room_state_preserializes_members_once_per_broadcast(self) -> None:
        rt = self._make_runtime()
        rt.cfg["host"]["room_name"] = "squad-room"

        # 空房间跳过成员表序列化
        with patch.object(
            protocol_messages, "_build_member_rows", wraps=protocol_messages._build_member_rows
        ) as build_rows:
            rt.broadcast_room_state()
            self.assertEqual(build_rows.call_count, 0)

        pairs: list[tuple[socket.socket, ClientInfo]] = []
        for idx, mid in enumerate(("viewer:1", "viewer:2", "peer:1")):
            s, c = socket.socketpair()
            self.addCleanup(s.close)
            self.addCleanup(c.close)
            info = ClientInfo(("127.0.0.1", 5200 + idx), username=f"user-{idx}")
            if mid.startswith("peer:"):
                info.share_id = mid
            else:
                info.viewer_id = mid
            pairs.append((s, info))
        with rt.clients_lock:
            for s, info in pairs:
                rt.clients[s] = info

        sent_by_id: dict[str, dict] = {}

        def _capture(member_id: str):
            def _fake_raw(_sock: socket.socket, frame: bytes, send_timeout: float = 2.0) -> None:
                buf = RecvBuffer()
                buf.extend(frame)
                item = buf.pop()
                self.assertIsNotNone(item)
                assert item is not None
                kind, payload, _raw = item
                self.assertEqual(kind, MSG_CTRL)
                sent_by_id[member_id] = json.loads(bytes(payload).decode("utf-8"))

            return _fake_raw

        with (
            patch.object(
                protocol_messages, "_build_member_rows", wraps=protocol_messages._build_member_rows
            ) as build_rows,
            patch.object(pairs[0][1], "send_raw_sync", side_effect=_capture("viewer:1")),
            patch.object(pairs[1][1], "send_raw_sync", side_effect=_capture("viewer:2")),
            patch.object(pairs[2][1], "send_raw_sync", side_effect=_capture("peer:1")),
        ):
            rt.broadcast_room_state()
            self.assertEqual(build_rows.call_count, 1)

        self.assertEqual(set(sent_by_id.keys()), {"viewer:1", "viewer:2", "peer:1"})
        for mid, msg in sent_by_id.items():
            state = parse_room_state(msg)
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual(state.room_name, "squad-room")
            self.assertEqual(state.self_id, mid)
            self.assertEqual({m.id for m in state.members}, {"viewer:1", "viewer:2", "peer:1"})
            self.assertEqual([m.id for m in state.members if m.is_self], [mid])

    def test_broadcast_room_state_does_not_block_healthy_clients_when_one_stalls(self) -> None:
        rt = self._make_runtime()
        rt.cfg["host"]["room_name"] = "squad-room"

        stalled_s, stalled_c = socket.socketpair()
        self.addCleanup(stalled_s.close)
        self.addCleanup(stalled_c.close)
        stalled_info = ClientInfo(("127.0.0.1", 5100), username="stalled")
        stalled_info.viewer_id = "viewer:1"
        stalled_info.sender_active = True

        healthy_pairs: list[tuple[socket.socket, socket.socket, ClientInfo]] = []
        for idx in range(4):
            hs, hc = socket.socketpair()
            self.addCleanup(hs.close)
            self.addCleanup(hc.close)
            hc.settimeout(2.0)
            hi = ClientInfo(("127.0.0.1", 5101 + idx), username=f"healthy-{idx}")
            hi.viewer_id = f"viewer:{idx + 2}"
            hi.sender_active = True
            healthy_pairs.append((hs, hc, hi))

        # 将卡死客户端放在 clients 首位，若回退为同步顺序写入必触发队头阻塞
        with rt.clients_lock:
            rt.clients[stalled_s] = stalled_info
            for hs, _hc, hi in healthy_pairs:
                rt.clients[hs] = hi

        stalled_entered = threading.Event()
        release_stalled = threading.Event()

        def _stalled_send_raw(
            _sock: socket.socket, _frame: bytes, send_timeout: float = 2.0
        ) -> None:
            stalled_entered.set()
            release_stalled.wait(timeout=2.0)
            raise OSError("stalled socket write timed out")

        sender_threads: list[threading.Thread] = []
        stalled_th = threading.Thread(
            target=client_sender_loop,
            args=(stalled_s, stalled_info, rt),
            daemon=True,
        )
        sender_threads.append(stalled_th)
        for hs, _hc, hi in healthy_pairs:
            sender_threads.append(
                threading.Thread(
                    target=client_sender_loop,
                    args=(hs, hi, rt),
                    daemon=True,
                )
            )

        with patch.object(stalled_info, "send_raw_sync", side_effect=_stalled_send_raw):
            for th in sender_threads:
                th.start()
            try:
                t0 = time.monotonic()
                rt.broadcast_room_state()
                broadcast_ms = (time.monotonic() - t0) * 1000.0
                self.assertLess(broadcast_ms, 50.0)

                # 所有健康观众必须在 200ms 内收到完整 ROOM_STATE（不被卡死客户端阻塞）
                for _hs, hc, hi in healthy_pairs:
                    raw_msg = recv_msg(hc, deadline=time.monotonic() + 1.0)
                    state = parse_room_state(raw_msg)
                    self.assertIsNotNone(state)
                    assert state is not None
                    self.assertEqual(raw_msg["action"], Act.ROOM_STATE.value)
                    self.assertEqual(state.room_name, "squad-room")
                    self.assertEqual(state.self_id, hi.member_id)
                    self.assertEqual(len(state.members), 5)
                delivery_ms = (time.monotonic() - t0) * 1000.0
                self.assertLess(delivery_ms, 200.0)

                # 放行卡死客户端使其触发写入失败：仅淘汰卡死客户端，健康观众继续收到最新成员表
                self.assertTrue(stalled_entered.wait(timeout=1.0))
                release_stalled.set()
                stalled_th.join(timeout=2.0)
                self.assertFalse(stalled_th.is_alive())
                self.assertFalse(stalled_info.sender_active)

                with rt.clients_lock:
                    self.assertNotIn(stalled_s, rt.clients)
                    for hs, _hc, _hi in healthy_pairs:
                        self.assertIn(hs, rt.clients)

                for _hs, hc, hi in healthy_pairs:
                    updated_msg = recv_msg(hc, deadline=time.monotonic() + 1.0)
                    updated_state = parse_room_state(updated_msg)
                    self.assertIsNotNone(updated_state)
                    assert updated_state is not None
                    self.assertEqual(updated_state.self_id, hi.member_id)
                    self.assertEqual(len(updated_state.members), 4)
                    self.assertNotIn("viewer:1", {m.id for m in updated_state.members})
            finally:
                release_stalled.set()
                stalled_info.stop_sender()
                for _hs, _hc, hi in healthy_pairs:
                    hi.stop_sender()
                for th in sender_threads:
                    th.join(timeout=2.0)

    def test_update_capture_allows_explicit_none_region_reset(self) -> None:
        rt = self._make_runtime()
        region = {"left": 10, "top": 20, "width": 640, "height": 480}
        with patch("cooppeek.host.runtime.save_config", return_value=True):
            rt.update_capture(region=region)
            self.assertEqual(rt.slot["region"], region)
            rt.update_capture(region=None)
            self.assertIsNone(rt.slot["region"])

    def test_snapshot_contains_expected_keys(self) -> None:
        rt = self._make_runtime()
        snap = rt.get_snapshot()
        self.assertIn("clients", snap)
        self.assertIn("perf", snap)
        self.assertIn("bitrate_kbps", snap["perf"])
        self.assertIn("codec_name", snap["perf"])
        self.assertIn("net_status", snap)

    def test_snapshot_exports_member_id(self) -> None:
        rt = self._make_runtime()
        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        for sk in (s1, c1, s2, c2):
            self.addCleanup(sk.close)
        info1 = ClientInfo(("127.0.0.1", 5301), username="alice")
        info1.viewer_id = "viewer:1"
        info2 = ClientInfo(("127.0.0.1", 5302), username="bob")
        info2.viewer_id = "viewer:2"
        info2.share_id = "peer:1"
        with rt.clients_lock:
            rt.clients[s1] = info1
            rt.clients[s2] = info2

        snap = rt.get_snapshot()
        by_user = {row["username"]: row for row in snap["clients"]}
        self.assertEqual(by_user["alice"]["member_id"], "viewer:1")
        self.assertEqual(by_user["bob"]["member_id"], "peer:1")

    def test_kick_client_sends_kick_drops_only_target_and_unregisters_sharer(self) -> None:
        rt = self._make_runtime()
        s_sharer, c_sharer = socket.socketpair()
        s_viewer, c_viewer = socket.socketpair()
        for sk in (s_sharer, c_sharer, s_viewer, c_viewer):
            self.addCleanup(sk.close)
        c_sharer.settimeout(2.0)
        c_viewer.settimeout(2.0)

        sharer = ClientInfo(("127.0.0.1", 5401), username="alice")
        sharer.viewer_id = "viewer:1"
        viewer = ClientInfo(("127.0.0.1", 5402), username="bob")
        viewer.viewer_id = "viewer:2"

        with rt.clients_lock:
            rt.clients[s_sharer] = sharer
            rt.clients[s_viewer] = viewer

        share_id = rt.register_sharer(sharer)
        # 消费注册共享者时的初始 ROOM_STATE
        _ = recv_msg(c_sharer, deadline=time.monotonic() + 2.0)
        _ = recv_msg(c_viewer, deadline=time.monotonic() + 2.0)
        viewer.watch_source = share_id

        th_sharer = threading.Thread(
            target=client_sender_loop, args=(s_sharer, sharer, rt), daemon=True
        )
        th_viewer = threading.Thread(
            target=client_sender_loop, args=(s_viewer, viewer, rt), daemon=True
        )
        th_sharer.start()
        th_viewer.start()
        deadline = time.monotonic() + 2.0
        while (
            not sharer.sender_active or not viewer.sender_active
        ) and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            self.assertTrue(rt.kick_client(share_id, "测试移出共享者"))
            # 幂等：重复踢出同一 member_id 返回 False
            self.assertFalse(rt.kick_client(share_id, "重复踢出"))

            kick_msg = recv_msg(c_sharer, deadline=time.monotonic() + 2.0)
            self.assertEqual(kick_msg["action"], Act.KICK.value)
            self.assertEqual(kick_msg["code"], "kicked")
            self.assertEqual(kick_msg["reason"], "测试移出共享者")
            # 紧随其后套接字关闭（EOF）
            self.assertEqual(c_sharer.recv(16), b"")

            # 仅目标被移除，另一位观看者仍在线并已切回 local 且收到更新的 ROOM_STATE
            with rt.clients_lock:
                self.assertNotIn(s_sharer, rt.clients)
                self.assertIn(s_viewer, rt.clients)
            self.assertEqual(viewer.watch_source, "local")
            self.assertIsNone(rt.get_sharer(share_id)[0])

            room_msg = recv_msg(c_viewer, deadline=time.monotonic() + 2.0)
            state = parse_room_state(room_msg)
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual([m.id for m in state.members], ["viewer:2"])
        finally:
            sharer.stop_sender()
            viewer.stop_sender()
            th_sharer.join(timeout=2.0)
            th_viewer.join(timeout=2.0)

    def test_kick_all_and_drop_user_sessions_and_older_viewer_disconnect(self) -> None:
        rt = self._make_runtime()
        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        s3, c3 = socket.socketpair()
        for sk in (s1, c1, s2, c2, s3, c3):
            self.addCleanup(sk.close)
        for c in (c1, c2, c3):
            c.settimeout(2.0)

        i1 = ClientInfo(("127.0.0.1", 5501), username="alice")
        i1.viewer_id = "viewer:1"
        i2 = ClientInfo(("127.0.0.1", 5502), username="alice")
        i2.viewer_id = "viewer:2"
        i3 = ClientInfo(("127.0.0.1", 5503), username="bob")
        i3.viewer_id = "viewer:3"
        with rt.clients_lock:
            rt.clients[s1] = i1
            rt.clients[s2] = i2
            rt.clients[s3] = i3

        # 撤销 alice 的全部会话：仅断开 2 个 alice 连接，bob 不受影响
        dropped_alice = rt.drop_user_sessions("alice")
        self.assertEqual(dropped_alice, 2)
        for c in (c1, c2):
            m = recv_msg(c, deadline=time.monotonic() + 2.0)
            self.assertEqual(m["action"], Act.KICK.value)
            self.assertEqual(m["code"], "account_revoked")
            self.assertEqual(c.recv(16), b"")
        with rt.clients_lock:
            self.assertEqual(list(rt.clients.keys()), [s3])

        # 消费掉 bob 收到的 ROOM_STATE 广播
        _ = recv_msg(c3, deadline=time.monotonic() + 2.0)

        # 全员踢出：断开剩余 bob（即便旧版观看端忽略 Act.KICK 也会被 drop_client 断开）
        dropped_all = rt.kick_all("房间结束")
        self.assertEqual(dropped_all, 1)
        m3 = recv_msg(c3, deadline=time.monotonic() + 2.0)
        self.assertEqual(m3["action"], Act.KICK.value)
        self.assertEqual(m3["reason"], "房间结束")
        self.assertEqual(c3.recv(16), b"")
        with rt.clients_lock:
            self.assertEqual(len(rt.clients), 0)
        self.assertFalse(rt.stop_event.is_set())

    def test_update_video_persists_applies_live_bitrate_and_updates_abr_ceiling(self) -> None:
        from cooppeek.host.server import _perf_tick
        from cooppeek.media.pipeline import PipelineParams

        class _DummyEnc:
            available = True

            def __init__(self, bps: int) -> None:
                self.bitrate = bps
                self.calls: list[int] = []

            def set_bitrate(self, bps: int) -> bool:
                self.calls.append(bps)
                self.bitrate = bps
                return True

        rt = self._make_runtime()
        enc = _DummyEnc(2_000_000)
        with rt.codec_lock:
            rt.video_encoder = enc  # type: ignore[assignment]
        with rt.slot_lock:
            rt.slot["bitrate"] = 2_000_000

        # 构造一个本地观看者并让发送链路保持健康，使 ABR 走恢复分支
        s1, s2 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(s2.close)
        viewer = ClientInfo(("127.0.0.1", 61001), username="v1")
        viewer.watch_source = "local"
        with rt.clients_lock:
            rt.clients[s1] = viewer
        with rt.stats_lock:
            rt.stats["send_fps"] = 30.0
            rt.stats["avg_send_ms"] = 2.0

        # 启动期 params.max_bitrate 固定为 2500 kbps
        rt.cfg["host"]["codec"]["max_bitrate_kbps"] = 2500
        params = PipelineParams.from_config(rt.cfg)
        self.assertEqual(params.max_bitrate, 2_500_000)

        # 用户调高码率至 4000 kbps 并保存旧版 FFmpeg 名称 h264_nvenc
        with patch("cooppeek.host.runtime.save_config", return_value=True) as mock_save:
            saved = rt.update_video(
                fps=45,
                scale=0.8,
                encoder="h264_nvenc",
                bitrate_kbps=4000,
                adaptive=True,
            )
        self.assertTrue(saved)
        mock_save.assert_called_once()
        self.assertEqual(rt.cfg["host"]["codec"]["encoder"], "nvenc")
        self.assertEqual(rt.slot["fps"], 45)
        self.assertAlmostEqual(float(rt.slot["scale"]), 0.8)
        self.assertEqual(rt.target_bitrate, 4_000_000)
        self.assertEqual(rt.max_bitrate, 4_000_000)
        self.assertEqual(enc.calls, [4_000_000])

        # 模拟拥塞后当前码率降到 2400 kbps，ABR 应能恢复超过启动期 2500 kbps 上限直达 4000 kbps
        with rt.slot_lock:
            rt.slot["bitrate"] = 2_400_000
        with rt.stats_lock:
            rt.stats["last_abr_at"] = 0.0
        _perf_tick(rt, params)
        self.assertGreater(enc.bitrate, params.max_bitrate)
        self.assertLessEqual(enc.bitrate, 4_000_000)

        # 用户主动调低目标码率至 1500 kbps 后，ABR 不得再将其拉高到 1500 kbps 以上
        with patch("cooppeek.host.runtime.save_config", return_value=True):
            rt.update_video(bitrate_kbps=1500)
        self.assertEqual(rt.max_bitrate, 1_500_000)
        self.assertEqual(enc.bitrate, 1_500_000)
        with rt.stats_lock:
            rt.stats["last_abr_at"] = 0.0
        calls_before = len(enc.calls)
        _perf_tick(rt, params)
        self.assertEqual(len(enc.calls), calls_before)

    def test_update_video_propagates_target_width_encoder_sel_and_jpeg_switch(self) -> None:
        rt = self._make_runtime()
        self.assertEqual(rt.slot["target_width"], 1280)
        self.assertEqual(rt.slot["encoder_sel"], "auto")

        class _DummyEnc:
            available = True

            def __init__(self) -> None:
                self.calls: list[int] = []

            def set_bitrate(self, bps: int) -> bool:
                self.calls.append(bps)
                return True

        enc = _DummyEnc()
        with rt.codec_lock:
            rt.video_encoder = enc  # type: ignore[assignment]

        with patch("cooppeek.host.runtime.save_config", return_value=True):
            rt.update_video(target_width=1920, encoder="hevc_qsv")
        self.assertEqual(rt.cfg["host"]["codec"]["target_width"], 1920)
        self.assertEqual(rt.cfg["host"]["codec"]["encoder"], "qsv")
        self.assertEqual(rt.slot["target_width"], 1920)
        self.assertEqual(rt.slot["encoder_sel"], "qsv")
        self.assertTrue(rt.force_key)

        # 切到原始分辨率（0）与 jpeg 模式：清空 video_encoder、更新 telemetry 且不向旧编码器下发码率
        rt.force_key = False
        with patch("cooppeek.host.runtime.save_config", return_value=True):
            rt.update_video(target_width=0, encoder="jpeg", bitrate_kbps=3200)
        self.assertEqual(rt.cfg["host"]["codec"]["target_width"], 0)
        self.assertEqual(rt.slot["target_width"], 0)
        self.assertEqual(rt.slot["encoder_sel"], "jpeg")
        self.assertTrue(rt.force_key)
        self.assertIsNone(rt.video_encoder)
        self.assertEqual(rt.stats["codec_name"], "jpeg")
        self.assertEqual(enc.calls, [])

    def test_tunnel_selfcheck_structured_rejections_wake_and_reread_public_addr(self) -> None:
        rt = self._make_runtime()

        # 1. frpc 未运行时必须返回结构化拒绝
        with patch.object(rt.frp, "is_running", return_value=False):
            res = rt.ensure_tunnel_selfcheck()
        self.assertFalse(res.started)
        self.assertEqual(res.reason, "frp_not_running")

        # 2. public_addr 为空或无效时返回结构化拒绝
        with patch.object(rt.frp, "is_running", return_value=True):
            rt.cfg["host"]["frp"]["public_addr"] = ""
            res_empty = rt.ensure_tunnel_selfcheck()
            self.assertFalse(res_empty.started)
            self.assertEqual(res_empty.reason, "empty_public_addr")

            rt.cfg["host"]["frp"]["public_addr"] = "example.com:99999"
            res_bad = rt.ensure_tunnel_selfcheck()
            self.assertFalse(res_bad.started)
            self.assertEqual(res_bad.reason, "invalid_public_addr")

            # 3. 首次启动探测旧地址，随后进入 600s 休眠；更新地址后再次触发应立即唤醒并重读新地址
            probed: list[tuple[str, int]] = []
            first_done = threading.Event()
            second_done = threading.Event()

            def _fake_connect(addr: tuple[str, int], timeout: float = 8.0) -> socket.socket:
                del timeout
                probed.append(addr)
                if len(probed) == 1:
                    first_done.set()
                else:
                    second_done.set()
                raise OSError("simulated unreachable")

            rt.cfg["host"]["frp"]["public_addr"] = "old.example.test:20001"
            with patch("cooppeek.host.server.socket.create_connection", side_effect=_fake_connect):
                res_start = rt.ensure_tunnel_selfcheck(delay=0.0)
                self.assertTrue(res_start.started)
                self.assertEqual(res_start.reason, "started")
                self.assertTrue(first_done.wait(timeout=2.0))
                self.assertEqual(probed[0], ("old.example.test", 20001))

                # 修改 public_addr 并再次触发：应立即唤醒休眠线程并探测新地址
                rt.cfg["host"]["frp"]["public_addr"] = "new.example.test:20002"
                t0 = time.monotonic()
                res_wake = rt.ensure_tunnel_selfcheck(delay=0.0)
                self.assertTrue(res_wake.started)
                self.assertEqual(res_wake.reason, "woken")
                self.assertTrue(second_done.wait(timeout=2.0))
                self.assertLess(time.monotonic() - t0, 2.0)
                self.assertEqual(probed[-1], ("new.example.test", 20002))

    def test_tunnel_selfcheck_emits_busy_status_during_start_wake_and_probe(self) -> None:
        rt = self._make_runtime()
        rt.cfg["host"]["frp"]["public_addr"] = "busy.example.test:20001"
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        observed_during_connect: list[tuple[str, str]] = []

        def _blocking_connect(addr: tuple[str, int], timeout: float = 8.0) -> socket.socket:
            del addr, timeout
            snap = rt.get_snapshot()["net_status"]
            observed_during_connect.append((str(snap["state"]), str(snap["detail"])))
            entered.set()
            release.wait(timeout=2.0)
            raise OSError("simulated timeout")

        running = [True]
        with (
            patch.object(rt.frp, "is_running", side_effect=lambda: running[0]),
            patch("cooppeek.host.server.socket.create_connection", side_effect=_blocking_connect),
        ):
            # 1) 首次启动立即置 busy，并在进入连接阶段前保持 busy
            res_start = rt.ensure_tunnel_selfcheck(delay=0.0)
            self.assertTrue(res_start.started)
            self.assertEqual(res_start.reason, "started")
            self.assertTrue(entered.wait(timeout=2.0))
            self.assertEqual(observed_during_connect[0][0], "busy")
            self.assertIn("busy.example.test:20001", observed_during_connect[0][1])

            # 释放阻塞后转入 fail
            release.set()
            deadline = time.monotonic() + 2.0
            while (
                time.monotonic() < deadline and rt.get_snapshot()["net_status"]["state"] != "fail"
            ):
                time.sleep(0.01)
            self.assertEqual(rt.get_snapshot()["net_status"]["state"], "fail")

            # 2) 唤醒已有自检线程时同样先置 busy
            entered.clear()
            release.clear()
            rt.cfg["host"]["frp"]["public_addr"] = "wake.example.test:20002"
            res_wake = rt.ensure_tunnel_selfcheck(delay=0.0)
            self.assertTrue(res_wake.started)
            self.assertEqual(res_wake.reason, "woken")
            self.assertTrue(entered.wait(timeout=2.0))
            self.assertEqual(observed_during_connect[-1][0], "busy")
            self.assertIn("wake.example.test:20002", observed_during_connect[-1][1])
            release.set()

            # 3) frpc 停止后再次唤醒：线程退出并重置状态为 unknown / 未自检
            deadline = time.monotonic() + 2.0
            while (
                time.monotonic() < deadline and rt.get_snapshot()["net_status"]["state"] != "fail"
            ):
                time.sleep(0.01)
            running[0] = False
            rt._selfcheck_wake.set()
            deadline = time.monotonic() + 2.0
            while (
                time.monotonic() < deadline
                and rt.get_snapshot()["net_status"]["state"] != "unknown"
            ):
                time.sleep(0.01)
            final_net = rt.get_snapshot()["net_status"]
            self.assertEqual(final_net["state"], "unknown")
            self.assertEqual(final_net["detail"], "未自检")

    def test_local_pause_gates_local_demand_without_dropping_clients_or_peers(self) -> None:
        rt = self._make_runtime()
        s_viewer, c_viewer = socket.socketpair()
        s_peer, c_peer = socket.socketpair()
        for s in (s_viewer, c_viewer, s_peer, c_peer):
            self.addCleanup(s.close)

        viewer = ClientInfo(("127.0.0.1", 5301), username="alice")
        viewer.viewer_id = "viewer:1"
        viewer.watch_source = "local"
        peer = ClientInfo(("127.0.0.1", 5302), username="bob")
        peer.viewer_id = "viewer:2"
        peer.watch_source = "peer:1"

        with rt.clients_lock:
            rt.clients[s_viewer] = viewer
            rt.clients[s_peer] = peer

        self.assertFalse(rt.is_local_paused())
        self.assertFalse(rt.get_snapshot()["local_paused"])
        self.assertTrue(rt.sync_local_demand())
        self.assertTrue(rt.local_demand_evt.is_set())

        # 暂停本机画面：清空 local_demand_evt，但保留所有已连接客户端与快照标记
        rt.force_key = False
        self.assertTrue(rt.set_local_paused(True))
        self.assertTrue(rt.is_local_paused())
        self.assertTrue(rt.get_snapshot()["local_paused"])
        self.assertFalse(rt.local_demand_evt.is_set())
        self.assertFalse(rt.sync_local_demand())
        self.assertEqual(len(rt.clients), 2)

        # 恢复本机画面：有 local 观众时立即置位 force_key 并唤醒 local_demand_evt
        rt.force_key = False
        self.assertFalse(rt.set_local_paused(False))
        self.assertFalse(rt.is_local_paused())
        self.assertFalse(rt.get_snapshot()["local_paused"])
        self.assertTrue(rt.local_demand_evt.is_set())
        self.assertTrue(rt.force_key)

        # 无 local 观众时，取消暂停不应错误拉起 local_demand_evt
        viewer.watch_source = "peer:1"
        self.assertFalse(rt.sync_local_demand())
        self.assertFalse(rt.local_demand_evt.is_set())
        self.assertTrue(rt.set_local_paused(True))
        self.assertFalse(rt.set_local_paused(False))
        self.assertFalse(rt.local_demand_evt.is_set())

        # 暂停期间执行 shutdown 仍应唤醒 local_demand_evt 以便工作线程干净退出
        self.assertTrue(rt.set_local_paused(True))
        self.assertFalse(rt.local_demand_evt.is_set())
        rt.shutdown()
        self.assertTrue(rt.stop_event.is_set())
        self.assertTrue(rt.local_demand_evt.is_set())


class TestAuthRateLimiter(unittest.TestCase):
    def test_sliding_window_progressive_backoff_and_recovery(self) -> None:
        limiter = AuthRateLimiter(
            window_s=60.0,
            user_max_failures=5,
            ip_max_failures=15,
            base_cooldown_s=15.0,
            max_cooldown_s=60.0,
        )
        addr = ("198.51.100.7", 51000)

        for idx in range(4):
            self.assertFalse(limiter.record_failure(addr, "alice", now=100.0 + idx))
            self.assertFalse(limiter.is_blocked(addr, "alice", now=100.0 + idx))

        # 第 5 次失败触发首轮 15s 冷却
        self.assertTrue(limiter.record_failure(addr, "alice", now=104.0))
        self.assertTrue(limiter.is_blocked(addr, "alice", now=118.9))
        self.assertAlmostEqual(limiter.retry_after(addr, "alice", now=104.0), 15.0)

        # 冷却结束后恢复允许尝试
        self.assertFalse(limiter.is_blocked(addr, "alice", now=119.0))
        self.assertEqual(limiter.retry_after(addr, "alice", now=119.0), 0.0)

        # 窗口内再次失败进入渐进退避：30s -> 60s
        self.assertTrue(limiter.record_failure(addr, "alice", now=119.0))
        self.assertAlmostEqual(limiter.retry_after(addr, "alice", now=119.0), 30.0)
        self.assertTrue(limiter.record_failure(addr, "alice", now=149.0))
        self.assertAlmostEqual(limiter.retry_after(addr, "alice", now=149.0), 60.0)

        # 继续在窗口内失败仍受 max_cooldown_s 封顶约束（不会无限指数增长）
        self.assertTrue(limiter.record_failure(addr, "alice", now=150.0))
        self.assertAlmostEqual(limiter.retry_after(addr, "alice", now=150.0), 60.0)

        # 静默超过冷却与滑动窗口后状态被裁剪，重新开始计数
        self.assertFalse(limiter.is_blocked(addr, "alice", now=280.0))
        self.assertNotIn("alice", limiter._user_buckets)

    def test_ipv4_mapped_normalization_and_shared_loopback_isolation(self) -> None:
        limiter = AuthRateLimiter(
            window_s=60.0,
            user_max_failures=5,
            ip_max_failures=15,
            base_cooldown_s=15.0,
            max_cooldown_s=60.0,
        )
        # 5 次失败锁定 alice，但同在 127.0.0.1（如 SakuraFrp 隧道）的 bob 不受阻断
        for idx in range(5):
            addr = ("::ffff:127.0.0.1" if idx % 2 else "127.0.0.1", 50000 + idx)
            limiter.record_failure(addr, "alice", now=200.0 + idx)

        self.assertTrue(limiter.is_blocked(("127.0.0.1", 50100), "alice", now=205.0))
        self.assertTrue(limiter.is_blocked(("::ffff:127.0.0.1", 50101), "alice", now=205.0))
        self.assertFalse(limiter.is_blocked(("127.0.0.1", 50102), "bob", now=205.0))

        # 同一 IP 对大量不同用户名继续喷洒试探，达到单 IP 上限 15 次后触发 IP 级锁定
        for idx in range(10):
            limiter.record_failure(("::FFFF:127.0.0.1", 50200 + idx), f"spray_{idx}", now=206.0)
        self.assertTrue(limiter.is_blocked(("127.0.0.1", 50300), "charlie", now=206.5))
        self.assertTrue(limiter.is_blocked(("::ffff:127.0.0.1", 50301), "charlie", now=206.5))

    def test_success_resets_user_counter_without_laundering_other_users(self) -> None:
        limiter = AuthRateLimiter(
            window_s=60.0,
            user_max_failures=5,
            ip_max_failures=15,
            base_cooldown_s=15.0,
            max_cooldown_s=60.0,
        )
        addr = ("127.0.0.1", 52000)

        # alice 误输 2 次后成功登录，用户名与对应 IP 计数均清零
        limiter.record_failure(addr, "alice", now=300.0)
        limiter.record_failure(addr, "alice", now=301.0)
        limiter.record_success(addr, "alice", now=302.0)
        self.assertNotIn("alice", limiter._user_buckets)
        self.assertNotIn("127.0.0.1", limiter._ip_buckets)

        # 对 alice 失败 4 次后，其他账号 bob 登录成功不能洗白 alice 或其产生的 IP 失败计数
        for idx in range(4):
            limiter.record_failure(addr, "alice", now=310.0 + idx)
        limiter.record_success(addr, "bob", now=315.0)
        self.assertIn("alice", limiter._user_buckets)
        self.assertEqual(len(limiter._ip_buckets["127.0.0.1"].failures), 4)

    def test_memory_is_bounded_under_random_username_and_ip_flood(self) -> None:
        limiter = AuthRateLimiter(max_keys=4)
        for idx in range(20):
            limiter.record_failure((f"198.51.100.{idx}", 50000), f"user_{idx}", now=400.0 + idx)
        self.assertLessEqual(len(limiter._user_buckets), 4)
        self.assertLessEqual(len(limiter._ip_buckets), 4)


class TestRegistrationRateLimiter(unittest.TestCase):
    def test_sliding_window_throttle_and_recovery(self) -> None:
        limiter = RegistrationRateLimiter(window_s=60.0, max_attempts=3)
        addr_v4 = ("127.0.0.1", 51000)
        addr_v6 = ("::ffff:127.0.0.1", 51001)

        self.assertTrue(limiter.try_acquire(addr_v4, now=100.0))
        self.assertTrue(limiter.try_acquire(addr_v6, now=110.0))
        self.assertFalse(limiter.is_blocked(addr_v4, now=115.0))
        self.assertTrue(limiter.try_acquire(addr_v4, now=120.0))

        # 达到窗口上限后，IPv4 与 IPv4-mapped IPv6 均被限流
        self.assertTrue(limiter.is_blocked(addr_v4, now=120.5))
        self.assertTrue(limiter.is_blocked(addr_v6, now=120.5))
        self.assertFalse(limiter.try_acquire(addr_v6, now=121.0))
        self.assertAlmostEqual(limiter.retry_after(addr_v4, now=121.0), 39.0)

        # 最早一次记录（100.0）滑出 60s 窗口后恢复允许
        self.assertFalse(limiter.is_blocked(addr_v4, now=160.1))
        self.assertTrue(limiter.try_acquire(addr_v4, now=160.1))
        self.assertTrue(limiter.is_blocked(addr_v4, now=160.2))

    def test_memory_is_bounded_under_ip_flood(self) -> None:
        limiter = RegistrationRateLimiter(window_s=60.0, max_attempts=3, max_keys=4)
        for idx in range(20):
            self.assertTrue(limiter.try_acquire((f"198.51.100.{idx}", 50000), now=200.0 + idx))
        self.assertLessEqual(len(limiter._ip_attempts), 4)


class TestHostRuntimeServerLifecycle(unittest.TestCase):
    def test_stop_and_restart_server_reloads_encoder_and_preserves_frp(self) -> None:
        import copy
        from unittest.mock import patch

        from cooppeek.core.constants import DEFAULT_CONFIG
        from cooppeek.host.client import ClientInfo

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = port
        cfg["host"]["codec"]["encoder"] = "auto"
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        s1, c1 = socket.socketpair()
        self.addCleanup(s1.close)
        self.addCleanup(c1.close)

        with patch.object(rt.frp, "stop") as mock_frp_stop:
            ok, msg = rt.restart_server()
            self.assertTrue(ok, msg)
            snap = rt.get_snapshot()
            self.assertTrue(snap["server_up"])
            self.assertFalse(snap["server_stopped"])
            self.assertEqual(rt.startup_encoder, "auto")

            info = ClientInfo(("127.0.0.1", 5901), username="alice")
            info.viewer_id = "viewer:1"
            with rt.clients_lock:
                rt.clients[s1] = info

            self.assertTrue(rt.stop_server())
            snap_stopped = rt.get_snapshot()
            self.assertFalse(snap_stopped["server_up"])
            self.assertTrue(snap_stopped["server_stopped"])
            self.assertEqual(snap_stopped["clients"], [])
            mock_frp_stop.assert_not_called()

            # 修改编码器与码率后进程内重启，必须重载 startup_encoder 且不停止 frpc
            rt.cfg["host"]["codec"]["encoder"] = "x264"
            rt.cfg["host"]["codec"]["bitrate_kbps"] = 3200
            ok2, msg2 = rt.restart_server()
            self.assertTrue(ok2, msg2)
            self.assertEqual(rt.startup_encoder, "x264")
            self.assertEqual(rt.slot["encoder_sel"], "x264")
            self.assertEqual(rt.target_bitrate, 3200 * 1000)
            self.assertFalse(rt.stop_event.is_set())
            snap_restarted = rt.get_snapshot()
            self.assertTrue(snap_restarted["server_up"])
            self.assertFalse(snap_restarted["server_stopped"])
            mock_frp_stop.assert_not_called()

    def test_restart_server_recovers_after_port_conflict(self) -> None:
        import copy

        from cooppeek.core.constants import DEFAULT_CONFIG

        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["listen_host"] = "127.0.0.1"
        cfg["host"]["port"] = port
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)

        ok_fail, msg_fail = rt.restart_server()
        self.assertFalse(ok_fail)
        self.assertTrue(bool(rt.startup_error))
        self.assertIn(str(port), msg_fail)

        blocker.close()
        ok_retry, msg_retry = rt.restart_server()
        self.assertTrue(ok_retry, msg_retry)
        self.assertIsNone(rt.startup_error)
        self.assertTrue(rt.get_snapshot()["server_up"])


if __name__ == "__main__":
    unittest.main()
