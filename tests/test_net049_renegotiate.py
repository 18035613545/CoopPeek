# -*- coding: utf-8 -*-
"""net-049（v2.6）：协议次版本**重新协商**——共享端换版本后观看端不再按旧次版本解帧。

## 要修的是什么

`viewer.Channel._chal_capable` 是**跨连接持久缓存**。一旦它在某次连接上被置位，
后续重连走挑战-应答分支、**不再从回包里读 `proto`** —— 于是：

    self._host_minor  永远停在第一次探测时的值
    self._expect_seq  永远停在第一次探测时的值

后果：观看端连的共享端**换了版本**（或换了地址、后面换了机器）之后，观看端仍按
旧的次版本解帧。net-048 修好后这个后果已降级为"序号遥测字段不更新"（不再花屏），
**但它是个静默失同步**——没有任何日志、没有任何症状，只有"遥测字段不更新"。

## 修法与它为什么必须这样修

1. **host 侧只有一个出口**：`AUTH_RESULT` 回包统一由 `_auth_msg_body` 构造，
   **必然带 `proto`**。修前的 11 处发送点各写一份字面量，漏一处就复现故障。
2. **失败回包也必须带 proto**：若失败回包不带，观看端会把"这条回包没有 proto"
   读成"服务端不支持挑战-应答"，从而**永久拒绝明文口令**（比现状更糟）。
3. **viewer 侧每次连接都重新协商**：但**只更新、不清空**——回包的 proto 字段是
   **可选**的（1.5.0/1.6.0 的部分回包不带它），一缺就清空会把刚协商好的值抹掉。

## 覆盖的三条失败模式

| 模式 | 症状 | 断言 |
|---|---|---|
| host 漏带 proto | 观看端永远停在旧次版本 | `TestHostAuthResultAlwaysCarriesProto` |
| 失败回包漏带 proto | 观看端永久拒绝明文口令 | `TestHostAuthResultAlwaysCarriesProto` |
| viewer 刷新时清空 | 共享端升级后**反而**解不出帧 | `TestViewerProtoRefresh` |
"""

import socket
import threading
import unittest
from unittest import mock

import common
import host
import viewer
from common import PROTOCOL_VERSION, Act


class TestHostAuthResultAlwaysCarriesProto(unittest.TestCase):
    """host 侧：`AUTH_RESULT` 的**每一条**回包都必须带 `proto`。

    为什么这是"接线锁"而不是"行为测试"：`AUTH_RESULT` 的字段构造集中在
    `_auth_msg_body` 一处，本组断言的是"**只有这一处**在构造它"——
    即没有任何发送点绕过统一出口自己拼字面量。这是 net-049 修复的**核心保证**：
    修前 11 处各写一份，漏一处就复现静默失同步。
    """

    def test_auth_result_built_in_exactly_one_place(self):
        """`AUTH_RESULT` 这个字面量在 host.py 里只应出现在 `_auth_msg_body` 一处。"""
        import inspect
        src = inspect.getsource(host)
        hits = [(i + 1, ln) for i, ln in enumerate(src.splitlines())
                if "Act.AUTH_RESULT" in ln]
        self.assertEqual(
            len(hits), 1,
            "AUTH_RESULT 的构造点必须唯一（net-049）：发现 %d 处 —— %r。"
            "每处各拼一份字段，漏一处就复现'观看端永远按旧次版本解帧'的静默失同步。"
            % (len(hits), hits))

    def test_auth_msg_body_always_has_proto(self):
        body = host._auth_msg_body(True, "ok")
        self.assertEqual(body["action"], Act.AUTH_RESULT)
        self.assertTrue(body["ok"])
        self.assertEqual(body["msg"], "ok")
        self.assertEqual(body["proto"], list(PROTOCOL_VERSION))

    def test_auth_msg_body_failure_reply_also_has_proto(self):
        """**失败回包也必须带 proto**——这是 net-049 里最容易漏的一条。

        漏了的后果比不修更糟：观看端读到"没有 proto 的回包"会把能力缓存刷成
        False，从此**永久拒绝明文口令**，用户看到的是"输对了也登不进去"。
        """
        body = host._auth_msg_body(False, "用户名或密码错误")
        self.assertFalse(body["ok"])
        self.assertIn("proto", body)
        self.assertEqual(body["proto"], list(PROTOCOL_VERSION))

    def test_extra_cannot_override_core_fields(self):
        """`extra` 不得覆盖 action/ok/msg/proto——否则调用方能把 proto 改掉。"""
        body = host._auth_msg_body(True, "ok",
                                   extra={"proto": [2, 0], "ok": False,
                                          "action": "x", "extra": 1})
        self.assertEqual(body["proto"], list(PROTOCOL_VERSION))
        self.assertTrue(body["ok"])
        self.assertEqual(body["action"], Act.AUTH_RESULT)
        self.assertEqual(body["extra"], 1)

    def test_all_send_sites_route_through_helper(self):
        """host.py 里所有 AUTH_RESULT 发送点都必须经 `_auth_result` / `_auth_result_ctrl`。"""
        import inspect
        # 逐个函数检查：认证阶段两条路径 + 迟到认证分支
        for fn in (host._auth_required_phase, host._auth_optional_phase,
                   host._dispatch_ctrl):
            fsrc = inspect.getsource(fn)
            self.assertNotIn(
                '"action": Act.AUTH_RESULT', fsrc,
                "%s 仍在就地拼 AUTH_RESULT 字面量——必须走统一出口" % fn.__name__)
            self.assertNotIn(
                "'action': Act.AUTH_RESULT", fsrc,
                "%s 仍在就地拼 AUTH_RESULT 字面量——必须走统一出口" % fn.__name__)

    def test_reject_reply_carries_proto_over_socket(self):
        """socket 级端到端：拒绝回包确实带 proto。"""
        a, b = socket.socketpair()
        try:
            b.settimeout(5.0)
            t = threading.Thread(
                target=host._auth_required_phase,
                args=(a, ("127.0.0.1", 1), mock.Mock(), {"auth_timeout": 5}),
                daemon=True)
            t.start()
            common.send_msg(b, {"action": Act.PROBE, "user": "", "pass": "",
                                "proto": [2, 3]})
            reply = common.recv_msg(b)
            self.assertFalse(reply.get("ok"))
            self.assertEqual(reply.get("msg"), common.PROTO_SEQ_REJECT_MSG)
            # net-049 的核心断言：拒绝回包也带 proto
            self.assertEqual(reply.get("proto"), list(PROTOCOL_VERSION),
                             "拒绝回包必须带 proto（net-049）")
        finally:
            for s in (a, b):
                try:
                    s.close()
                except OSError:
                    pass


class TestViewerProtoRefresh(unittest.TestCase):
    """viewer 侧：每次连接都重新协商，且**只更新不清空**。"""

    def _channel(self):
        ch = viewer.Channel.__new__(viewer.Channel)
        ch._host_minor = None
        ch._expect_seq = False
        ch._chal_capable = None
        return ch

    def test_refresh_updates_minor_and_expect_seq(self):
        """共享端从 v2.4 升到 v2.6：观看端必须跟着更新。"""
        ch = self._channel()
        ch._host_minor = 4
        ch._expect_seq = True
        ch._chal_capable = True
        self.assertTrue(ch._refresh_host_proto({"proto": [2, 6]}))
        self.assertEqual(ch._host_minor, 6)
        self.assertTrue(ch._expect_seq)

    def test_refresh_downgrades_when_host_is_older(self):
        """反向：观看端连上了**更旧**的共享端，次版本必须跟着降。"""
        ch = self._channel()
        ch._host_minor = 6
        ch._expect_seq = True
        ch._chal_capable = True
        self.assertTrue(ch._refresh_host_proto({"proto": [2, 3]}))
        self.assertEqual(ch._host_minor, 3)
        self.assertFalse(ch._expect_seq, "v2.3 对端不带 seq，仍按 10 字节头解")

    def test_refresh_keeps_previous_value_when_field_missing(self):
        """回包**不带** proto 时必须保留原值——不能清空。

        这是本条最容易写错的地方：proto 字段在协议里是**可选**的
        （1.5.0/1.6.0 的部分回包不带它）。一缺就清空，等于"共享端升级后
        观看端反而解不出帧"——比不修更糟。
        """
        ch = self._channel()
        ch._host_minor = 4
        ch._expect_seq = True
        ch._chal_capable = True
        self.assertFalse(ch._refresh_host_proto({"ok": True}))
        self.assertEqual(ch._host_minor, 4, "字段缺失不得清空已协商的次版本")
        self.assertTrue(ch._expect_seq)

    def test_refresh_does_not_touch_chal_capable(self):
        """`_chal_capable` 不由刷新路径改——那是"是否实现挑战-应答"的结论。

        在这里改它会把 1.5.0 服务端**不带 proto 的登录成功回包**误读成
        "不支持挑战-应答"，从而在下次重连时永久拒绝明文口令
        （auth-003 想要防的那件事，反而被自己引入）。
        """
        ch = self._channel()
        ch._chal_capable = True
        ch._refresh_host_proto({"proto": [2, 6]})
        self.assertIs(ch._chal_capable, True)

        ch2 = self._channel()
        ch2._chal_capable = False
        ch2._refresh_host_proto({"proto": [2, 6]})
        self.assertIs(ch2._chal_capable, False,
                      "刷新路径不得改能力缓存（否则会永久拒绝明文口令）")

    def test_refresh_ignores_non_comparable_minor(self):
        """`[2, "4"]` / `[2, true]` / `[2, null]`：不采信，但也不清空原值。"""
        for minor in ("4", True, None, 4.0):
            with self.subTest(minor=minor):
                ch = self._channel()
                ch._host_minor = 4
                ch._expect_seq = True
                ch._refresh_host_proto({"proto": [2, minor]})
                self.assertIsNone(ch._host_minor,
                                  "非真 int 的次版本不得被采信")
                self.assertFalse(ch._expect_seq)

    def test_refresh_rejects_wrong_major(self):
        """主版本不同 → 字段不可用 → 保留原值（交给 proto_compatible 口径）。"""
        ch = self._channel()
        ch._host_minor = 4
        self.assertFalse(ch._refresh_host_proto({"proto": [3, 9]}))
        self.assertEqual(ch._host_minor, 4)

    def test_apply_probe_proto_still_works_unchanged(self):
        """`_apply_probe_proto`（首次探测，全量落账）语义**不变**。

        net-049 新增的是"刷新"路径，不是改"探测"路径：字段缺失时探测仍判
        "能力未知"（`_chal_capable=False`），这是 auth-003 的既有口径。
        """
        ch = self._channel()
        ch._apply_probe_proto({"ok": True, "proto": [2, 4]})
        self.assertIs(ch._chal_capable, True)
        self.assertTrue(ch._expect_seq)
        self.assertEqual(ch._host_minor, 4)

    def test_apply_probe_proto_without_field_clears(self):
        ch = self._channel()
        ch._host_minor = 4
        ch._expect_seq = True
        ch._apply_probe_proto({"ok": True})
        self.assertIsNone(ch._host_minor)
        self.assertFalse(ch._expect_seq)
        self.assertIs(ch._chal_capable, False)


class TestViewerRenegotiatesEveryConnection(unittest.TestCase):
    """端到端：重连到**另一个次版本**的共享端后，观看端按新次版本解帧。

    这是 net-049 的真实用户场景：先连 v2.4 的共享端，再连 v2.6 的共享端，
    第二次必须按 v2.6 解。
    """

    def test_reconnect_to_newer_host_updates_minor(self):
        ch = viewer.Channel.__new__(viewer.Channel)
        ch.name = "T"
        ch.owner = None
        ch.username = "alice"
        ch._password = "pw"
        ch.auth = {}
        ch._anon_ok = False
        ch._auth_probed = True
        ch._chal_capable = True          # 缓存已置位（net-049 的前提条件）
        ch._prompt_blocked_until = 0.0
        ch._auth_error_text = ""
        ch._last_auth_user = ""
        ch.auth_msg = ""
        ch._host_minor = 4
        ch._expect_seq = True
        ch._retry_delay = 0.0

        # 共享端回一个 AUTH_RESULT（net-049 之后必带 proto）
        reply = {"action": Act.AUTH_RESULT, "ok": True, "msg": "",
                 "proto": [2, 6]}
        with mock.patch.object(viewer, "send_msg"), \
                mock.patch.object(viewer, "recv_msg", return_value=reply), \
                mock.patch.object(viewer, "_dpapi_encrypt", return_value=None):
            ok = ch._authenticate(mock.Mock())
        self.assertTrue(ok, ch.auth_msg)
        # 关键断言：能力缓存一直是 True，但次版本已经被刷新
        self.assertIs(ch._chal_capable, True)
        self.assertEqual(ch._host_minor, 6, "重连后必须按新次版本解帧")
        self.assertTrue(ch._expect_seq)


class TestProtoMinorHelper(unittest.TestCase):
    """`_proto_minor_of` 的判据（两处共用一份，不能各写一遍）。"""

    def test_valid_minor(self):
        self.assertEqual(viewer._proto_minor_of({"proto": [2, 6]}), (True, 6))

    def test_missing_or_malformed(self):
        for reply in ({}, {"proto": None}, {"proto": "2.6"}, {"proto": [2]},
                      {"proto": [3, 6]}, None, "x"):
            with self.subTest(reply=reply):
                self.assertEqual(viewer._proto_minor_of(reply), (False, None))

    def test_non_int_minor_is_field_present_but_no_minor(self):
        """字段在、但次版本不可用 → (True, None)：主版本对、次版本畸形。"""
        for minor in ("4", True, None, 4.0):
            with self.subTest(minor=minor):
                self.assertEqual(viewer._proto_minor_of({"proto": [2, minor]}),
                                 (True, None))


if __name__ == "__main__":
    unittest.main()
