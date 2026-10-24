# -*- coding: utf-8 -*-
"""v2.0 · P0 一键接入：`invite.py` 的解析与生成。

## 为什么要有这个模块

队友要用上 TeamVision 今天要走六步，其中"知道公网地址并把它填对"是最容易出错
的一段：`frp.public_addr` 填错一个字符，用户看到的就是"连接提前关闭"，
而两端日志都"正常"——这类故障最耗用户与作者的时间。

本模块把这段变成"粘贴一段文本"。

## 覆盖的口径

- **判别顺序**：邀请码 → frpc 配置 → 裸地址。裸地址放最后，因为它几乎匹配
  任何含 `:` 的文本——放前面会把 frpc 配置误判成地址。
- **不猜**：推不出的字段留空（`public_addr` 要 `server_addr` + `remote_port`
  都有才推得出来），调用方如实提示用户手填。
- **不崩**：任何字段缺失都只是留空，不抛异常；真的什么都没解析出来才抛
  `InviteError`（消息是给用户看的，要说人话）。
- **不落盘、不外发**：纯函数，token 只在内存里过一遍。
"""

import unittest

import invite
from invite import InviteError

FRPC_SAMPLE = """[common]
server_addr = frps.example.com
server_port = 7000
token = abcdef123456

[[proxies]]
name = teamvision
type = tcp
local_ip = 127.0.0.1
local_port = 5700
remote_port = 20001
"""


class TestParseFrpcConfig(unittest.TestCase):
    def test_extracts_all_fields(self):
        out = invite.parse_frpc_config(FRPC_SAMPLE)
        self.assertEqual(out["token"], "abcdef123456")
        self.assertEqual(out["tunnel_ids"], "teamvision")
        self.assertEqual(out["local_port"], 5700)
        self.assertEqual(out["remote_port"], 20001)
        self.assertEqual(out["server_addr"], "frps.example.com")
        self.assertEqual(out["public_addr"], "frps.example.com:20001")

    def test_strips_quotes_around_token(self):
        """frpc 的 token 常带引号——不带掉会拼出错的 token。"""
        out = invite.parse_frpc_config('[common]\ntoken = "abc123"\n')
        self.assertEqual(out["token"], "abc123")

    def test_ignores_comments_and_blank_lines(self):
        out = invite.parse_frpc_config(
            "# 注释\n; 另一种注释\n\n[common]\ntoken = t1\n")
        self.assertEqual(out["token"], "t1")

    def test_tolerates_bom_and_zero_width(self):
        """从记事本/网页复制来的文本常带 BOM 或零宽字符。

        不清理的话 key 会多出看不见的尾巴，解析**静默失败**——
        "粘贴了却什么都没发生"是最难排查的一类故障。
        """
        out = invite.parse_frpc_config("﻿[common]\ntoken = t1\n")
        self.assertEqual(out["token"], "t1")

    def test_missing_remote_port_yields_empty_public_addr(self):
        """推不出公网地址时**留空**，不猜。"""
        out = invite.parse_frpc_config("[common]\ntoken = t1\n")
        self.assertEqual(out["public_addr"], "")
        self.assertEqual(out["remote_port"], 0)

    def test_server_addr_with_port_keeps_host_only(self):
        """`server_addr = node:7000` —— 公网地址是 node:<remote_port>，不是 node:7000。"""
        out = invite.parse_frpc_config(
            "[common]\nserver_addr = node.example.com:7000\n"
            "remote_port = 20001\ntoken = t\n")
        self.assertEqual(out["public_addr"], "node.example.com:20001")

    def test_ipv6_server_addr(self):
        out = invite.parse_frpc_config(
            "[common]\nserver_addr = [2001:db8::1]\nremote_port = 20001\ntoken = t\n")
        self.assertEqual(out["public_addr"], "[2001:db8::1]:20001")

    def test_bad_port_does_not_raise(self):
        """端口非法时留默认值——不崩、不猜。"""
        out = invite.parse_frpc_config(
            "[common]\nlocal_port = abc\nremote_port = 99999\ntoken = t\n")
        self.assertEqual(out["local_port"], 5700)
        self.assertEqual(out["remote_port"], 0)

    def test_garbage_raises_with_readable_message(self):
        with self.assertRaises(InviteError) as cm:
            invite.parse_frpc_config("hello world")
        self.assertIn("配置", str(cm.exception))

    def test_empty_raises(self):
        with self.assertRaises(InviteError):
            invite.parse_frpc_config("   ")


class TestInviteCode(unittest.TestCase):
    def test_roundtrip(self):
        code = invite.make_invite("192.168.1.100:5700", "我的小队", "阿明")
        out = invite.parse_invite(code)
        self.assertEqual(out["addr"], "192.168.1.100:5700")
        self.assertEqual(out["room_name"], "我的小队")
        self.assertEqual(out["display_name"], "阿明")

    def test_code_has_prefix_and_no_padding(self):
        code = invite.make_invite("1.2.3.4:5700")
        self.assertTrue(code.startswith("TV2:"))
        self.assertNotIn("=", code.split(":", 1)[1])

    def test_ipv6_addr_roundtrip(self):
        out = invite.parse_invite(invite.make_invite("[::1]:5700"))
        self.assertEqual(out["addr"], "[::1]:5700")

    def test_truncated_code_raises(self):
        with self.assertRaises(InviteError) as cm:
            invite.parse_invite("TV2:!!!not-base64!!!")
        self.assertIn("损坏", str(cm.exception))

    def test_wrong_prefix_raises(self):
        with self.assertRaises(InviteError) as cm:
            invite.parse_invite("http://example.com")
        self.assertIn("TV2", str(cm.exception))

    def test_empty_raises(self):
        with self.assertRaises(InviteError):
            invite.parse_invite("")

    def test_addr_must_be_valid(self):
        import base64
        import json
        raw = json.dumps({"a": "not-an-address"}).encode("utf-8")
        code = "TV2:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")
        with self.assertRaises(InviteError) as cm:
            invite.parse_invite(code)
        self.assertIn("地址", str(cm.exception))

    def test_make_invite_requires_explicit_port(self):
        """**必须带显式端口**。

        `parse_addr` 对无端口的输入会补默认端口 5700，于是"1.2.3.4"会被做成
        "1.2.3.4:5700"的邀请码——而公网地址的端口通常是隧道远端端口
        （几百到几万），补成 5700 的邀请码**必然连不上**，且邀请码看起来
        完全正常，用户根本看不出原因。宁可报错，也不发一个坏邀请码。
        """
        with self.assertRaises(InviteError) as cm:
            invite.make_invite("1.2.3.4")
        self.assertIn("端口", str(cm.exception))

    def test_make_invite_rejects_empty(self):
        with self.assertRaises(InviteError):
            invite.make_invite("")

    def test_missing_addr_raises(self):
        import base64
        import json
        raw = json.dumps({"r": "房间"}).encode("utf-8")
        code = "TV2:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")
        with self.assertRaises(InviteError) as cm:
            invite.parse_invite(code)
        self.assertIn("地址", str(cm.exception))


class TestParseAny(unittest.TestCase):
    """统一入口的**判别顺序**是本组的重点。"""

    def test_detects_invite(self):
        code = invite.make_invite("1.2.3.4:5700", "房间")
        out = invite.parse_any(code)
        self.assertEqual(out["kind"], "invite")
        self.assertEqual(out["addr"], "1.2.3.4:5700")

    def test_detects_frpc_config(self):
        out = invite.parse_any(FRPC_SAMPLE)
        self.assertEqual(out["kind"], "frpc")
        self.assertEqual(out["public_addr"], "frps.example.com:20001")

    def test_detects_bare_address(self):
        out = invite.parse_any("192.168.1.5:5700")
        self.assertEqual(out["kind"], "addr")
        self.assertEqual(out["addr"], "192.168.1.5:5700")

    def test_frpc_config_not_mistaken_for_address(self):
        """裸地址的判据几乎匹配任何含 `:` 的文本——放前面会把 frpc 配置误判。

        这条断言钉住的是**顺序**：邀请码 → frpc 配置 → 裸地址。
        """
        out = invite.parse_any(FRPC_SAMPLE)
        self.assertNotEqual(out["kind"], "addr")
        self.assertEqual(out["kind"], "frpc")

    def test_unrecognisable_raises(self):
        with self.assertRaises(InviteError) as cm:
            invite.parse_any("hello world")
        self.assertIn("无法识别", str(cm.exception))

    def test_empty_raises(self):
        with self.assertRaises(InviteError):
            invite.parse_any("")

    def test_bare_address_with_whitespace(self):
        out = invite.parse_any("  10.0.0.5:5700  ")
        self.assertEqual(out["addr"], "10.0.0.5:5700")


class TestNoSideEffects(unittest.TestCase):
    """本模块是**纯函数**：不碰磁盘、不碰网络、不碰配置。"""

    def test_module_does_not_import_io_or_network(self):
        import inspect
        src = inspect.getsource(invite)
        for banned in ("import os", "import socket", "import urllib",
                       "open(", "requests"):
            self.assertNotIn(banned, src,
                             "invite.py 必须是纯函数，不得引入 %r" % banned)


if __name__ == "__main__":
    unittest.main()
