# -*- coding: utf-8 -*-
"""v2.0 · P1/P2 的**端到端**用例：真实 TCP + 真实 HostRuntime，不打桩。

## 为什么单测不够

单元测试能锁住"字段名对不对""转发逻辑走没走通"，但锁不住**接起来**之后的事：

- 共享端把 `members` 塞进 `PEERS` 消息时，观看端到底收不收得到？
- 观看端发的 `share_request` 能不能穿过 host 到达**另一个**客户端？
- 房间里的"没在共享的人"是不是真的出现在 `members` 里（而不是只在 `peers` 里）？

这三件事每一件都曾经是"两边各自单测都过、接起来就不对"的典型。

## 覆盖的验收口径（设计文档 §7）

- **P1**：成员状态变化 → 1 秒内广播；观看端房间区正确渲染；成员离线 → 移除该行。
- **P2**：请求 → 转发 → 提示 → 接受 → roster 更新 → 源列表出现该成员，端到端一条。
"""

import copy
import json
import select
import socket
import time
import unittest

from common import (
    CODEC_H264,
    DEFAULT_CONFIG,
    MSG_CTRL,
    client_handshake,
    pack_video,
    parse_message,
    recv_msg,
    send_msg,
)
from host import HostRuntime


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def join_hub(port, name=""):
    """连接 hub 并完成握手（准入关闭），返回已入册 socket。"""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    client_handshake(s)
    send_msg(s, {"action": "probe", "user": name, "pass": ""})
    reply = recv_msg(s)
    assert reply.get("ok"), reply
    return s


def recv_kinds(sock, timeout=3.0):
    """收集一段时间内到达的消息，返回 [(kind, payload)]。"""
    out = []
    buf = b""
    end = time.time() + timeout
    while True:
        remaining = end - time.time()
        if remaining <= 0:
            break
        r, _, _ = select.select([sock], [], [], min(remaining, 0.2))
        if not r:
            continue
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        while True:
            consumed, kind, payload = parse_message(buf)
            if consumed == 0:
                break
            buf = buf[consumed:]
            out.append((kind, payload))
    return out


def ctrls(messages):
    return [json.loads(p) for k, p in messages if k == MSG_CTRL]


def wait_ctrl(sock, action, timeout=3.0):
    """等到某条指定 action 的控制消息；返回它或 None。"""
    for m in ctrls(recv_kinds(sock, timeout)):
        if m.get("action") == action:
            return m
    return None


def wait_ctrl_until(sock, action, pred, timeout=5.0):
    """等到某条 action 且**满足条件**的控制消息；返回它或 None。

    为什么不能只等"第一条 peers"：名单是**随状态变化广播**的，第一条往往
    是"只有我自己"的初始名单（对端还没注册成共享者）。等第一条会拿到
    一份过时的名单，然后断言"里面应该有 bob"就必然失败——而且失败得
    莫名其妙（名单明明是对的，只是早了半拍）。
    """
    end = time.time() + timeout
    while time.time() < end:
        remaining = end - time.time()
        if remaining <= 0:
            break
        for m in ctrls(recv_kinds(sock, min(remaining, 1.0))):
            if m.get("action") == action and pred(m):
                return m
    return None


class _Hub:
    """以线程方式启动真实 hub（HostRuntime.run_server）。"""

    def __init__(self, room_name="小队A"):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["port"] = _free_port()
        cfg["host"]["fps"] = 2
        cfg["host"]["perf"]["still"]["enabled"] = False
        cfg["host"]["codec"]["encoder"] = "jpeg"
        cfg["host"]["auth"]["enabled"] = False
        cfg["host"]["room_name"] = room_name
        self.runtime = HostRuntime(cfg)
        self.runtime.start_server()
        deadline = time.time() + 5
        while time.time() < deadline and self.runtime._server is None:
            time.sleep(0.05)
        self.port = self.runtime._server.getsockname()[1]

    def close(self):
        self.runtime.shutdown()


class TestRoomEndToEnd(unittest.TestCase):
    """房间在真实链路上的行为。

    **每个用例一个全新的 hub**：房间成员的 id（`peer:<n>` / `viewer:<n>`）是
    **进程内单调递增、断开不复用**的，共用一个 hub 会让上一个用例的成员
    残留，下一个用例的"peer:1 是谁"就不再成立——那种"前一个用例失败、
    后一个跟着失败"的连坐很难排查。这里用**独立 hub + 动态查 id** 两条一起上：
    独立保证干净，动态查保证即使将来 id 规则变了用例也不脆。
    """

    def setUp(self):
        self.hub = _Hub()

    def tearDown(self):
        self.hub.close()

    def _peer_id_of(self, sock, name):
        """从房间名单里查出某个成员的 `peer:<n>`（查不到返回 None）。"""
        msg = wait_ctrl_until(
            sock, "peers",
            lambda m: any(x.get("name") == name and x.get("sharing")
                          for x in m.get("members", [])),
            timeout=5.0)
        self.assertIsNotNone(msg, "应收到含 %s 的房间名单" % name)
        for m in msg.get("members", []):
            if m.get("name") == name and m.get("sharing"):
                return m["id"]
        return None

    def test_members_include_non_sharers(self):
        """**没在共享的人也在 `members` 里**——这是房间区存在的意义。

        旧版只有 `peers`（共享者列表），于是"没在共享的队友"在房间里
        **根本不存在**——用户看到的是一个空房间，以为队友没上线。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            # b 开共享，a 不开
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            # 判据要"bob 正在共享"——只等"名单里有 2 个人"会等到
            # "bob 已连上但还没被登记成共享者"的那半拍（members 已有他，
            # peers 还没有），然后拿一份半成品的名单去断言。
            msg = wait_ctrl_until(
                a, "peers",
                lambda m: len(m.get("peers", [])) >= 1
                and len(m.get("members", [])) >= 2,
                timeout=5.0)
            self.assertIsNotNone(msg)
            members = msg.get("members")
            self.assertIsInstance(members, list, "共享端应下发 members")
            self.assertEqual(len(members), 2)
            names = sorted(m["name"] for m in members)
            self.assertEqual(names, ["alice", "bob"])
            # a 没在共享 → 它在 members 里但不在 peers 里
            self.assertEqual([m["name"] for m in msg["peers"]], ["bob"])
            sharing = {m["name"]: m["sharing"] for m in members}
            self.assertTrue(sharing["bob"])
            self.assertFalse(sharing["alice"])
        finally:
            a.close()
            b.close()

    def test_self_id_marks_recipient_only(self):
        """`self_id` 只对收件人成立——a 收到的是 a 自己，b 收到的是 b 自己。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            msg_a = wait_ctrl_until(
                a, "peers", lambda m: len(m.get("peers", [])) >= 1,
                timeout=5.0)
            msg_b = wait_ctrl_until(
                b, "peers", lambda m: len(m.get("peers", [])) >= 1,
                timeout=5.0)
            self.assertIsNotNone(msg_a)
            self.assertIsNotNone(msg_b)
            ids_a = {m["id"] for m in msg_a["members"]}
            ids_b = {m["id"] for m in msg_b["members"]}
            self.assertIn(msg_a["self_id"], ids_a)
            self.assertIn(msg_b["self_id"], ids_b)
            # 两个人拿到的不是同一个"自己"
            self.assertNotEqual(msg_a["self_id"], msg_b["self_id"])
            # 自己的名字各是各的
            by_id_a = {m["id"]: m["name"] for m in msg_a["members"]}
            by_id_b = {m["id"]: m["name"] for m in msg_b["members"]}
            self.assertEqual(by_id_a[msg_a["self_id"]], "alice")
            self.assertEqual(by_id_b[msg_b["self_id"]], "bob")
        finally:
            a.close()
            b.close()

    def test_room_name_is_broadcast(self):
        """房间名随名单一起下发。"""
        a = join_hub(self.hub.port, name="alice")
        try:
            msg = wait_ctrl(a, "peers", timeout=3.0)
            self.assertIsNotNone(msg)
            self.assertEqual(msg.get("room", {}).get("name"), "小队A")
        finally:
            a.close()

    def test_member_leaving_removes_the_row(self):
        """成员离线 → 下一次名单里不再有他。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            msg = wait_ctrl_until(
                a, "peers",
                lambda m: any(x.get("name") == "bob" for x in m.get("members", [])),
                timeout=5.0)
            self.assertIsNotNone(msg)
            b.close()
            # 断开后 host 会广播新名单（等它落到 a 这条连接上）
            deadline = time.time() + 5
            last = None
            while time.time() < deadline:
                m = wait_ctrl(a, "peers", timeout=1.0)
                if m is not None:
                    last = m
                    if not any(x["name"] == "bob" for x in m["members"]):
                        break
            self.assertIsNotNone(last)
            self.assertFalse(any(x["name"] == "bob" for x in last["members"]),
                             "离线成员应从房间名单里消失")
        finally:
            a.close()
            try:
                b.close()
            except OSError:
                pass

    def test_share_request_reaches_the_target_member(self):
        """**P2 端到端**：a 请求 b 开共享 → b 收到 share_invite（带 a 的名字）。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            peer_id = self._peer_id_of(a, "bob")
            self.assertIsNotNone(peer_id, "b 应在房间里")
            recv_kinds(b, timeout=1.0)   # 排空 b 自己的 roster
            send_msg(a, {"action": "share_request", "target": peer_id})
            invite = wait_ctrl(b, "share_invite", timeout=3.0)
            self.assertIsNotNone(invite, "b 应收到 share_invite")
            self.assertEqual(invite.get("from"), "alice")
        finally:
            a.close()
            b.close()

    def test_share_request_for_unknown_target_is_ignored(self):
        """请求不存在的人 → **没人收到任何东西**（不乱发）。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            recv_kinds(a, timeout=1.5)
            recv_kinds(b, timeout=1.0)
            send_msg(a, {"action": "share_request", "target": "peer:99"})
            msgs = recv_kinds(b, timeout=1.5)
            self.assertFalse([m for m in ctrls(msgs)
                              if m.get("action") == "share_invite"],
                             "不存在的目标不该收到请求")
        finally:
            a.close()
            b.close()

    def test_old_style_client_still_works(self):
        """旧式客户端（只读 `peers`）不受影响——**向后兼容是硬要求**。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            msg = wait_ctrl_until(
                a, "peers", lambda m: len(m.get("peers", [])) >= 1,
                timeout=5.0)
            self.assertIsNotNone(msg)
            # 旧客户端只认 peers 这一段
            self.assertIn("peers", msg)
            self.assertEqual([p["name"] for p in msg["peers"]], ["bob"])
            self.assertEqual(msg["peers"][0]["id"], msg["members"][1]["id"])
        finally:
            a.close()
            b.close()

    def test_share_demand_told_to_unwatched_member(self):
        """**P3**：没人订阅时，host 告诉该成员"可以暂停上传"。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            # 房间状态节拍 1 秒一拍，最多等 3 秒
            demand = wait_ctrl(b, "share_demand", timeout=4.0)
            self.assertIsNotNone(demand, "host 应下发 share_demand")
            self.assertFalse(demand.get("active"),
                             "无人订阅时 active 应为 false")
        finally:
            a.close()
            b.close()

    def test_share_demand_active_when_subscribed(self):
        """有人订阅时，host 告诉该成员"继续上传"。"""
        a = join_hub(self.hub.port, name="alice")
        b = join_hub(self.hub.port, name="bob")
        try:
            b.sendall(pack_video(b"KEY", keyframe=True, codec=CODEC_H264))
            peer_id = self._peer_id_of(a, "bob")
            self.assertIsNotNone(peer_id)
            recv_kinds(b, timeout=1.0)
            send_msg(a, {"action": "watch", "source": peer_id})
            # 节拍最多 1 秒后才发现"有人订阅"
            deadline = time.time() + 5
            active = None
            while time.time() < deadline and not active:
                for m in ctrls(recv_kinds(b, timeout=1.0)):
                    if m.get("action") == "share_demand" and m.get("active"):
                        active = m.get("active")
            self.assertTrue(active, "有人订阅时应下发 active=true")
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
