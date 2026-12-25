# -*- coding: utf-8 -*-
"""检查邀请码回转与地址边界的剪贴板解析。"""

import base64
import json
import unittest

from cooppeek.core.constants import ROOM_MEMBER_NAME_MAX
from cooppeek.protocol.invite import (
    FrpcConfig,
    InviteError,
    InviteInfo,
    make_invite,
    parse_frpc_config,
    parse_invite,
)


class TestInvite(unittest.TestCase):
    def test_invite_round_trip_and_clipboard_cleanup(self) -> None:
        label = "队" * ROOM_MEMBER_NAME_MAX
        code = make_invite(" [2001:0db8:0:0::1]:65535 ", " " + label + "尾", " 小林 ")
        self.assertRegex(code, r"^CP3:[A-Za-z0-9_-]+$")
        pasted = " ﻿" + code[:4] + "​" + code[4:] + "　\n"
        info = InviteInfo("[2001:db8::1]:65535", label, "小林")
        self.assertEqual(parse_invite(pasted), info)
        self.assertEqual(parse_invite(make_invite("Example.TEST:1")), InviteInfo("example.test:1"))

    def test_invite_prefix_case_insensitive_and_leading_zero_width(self) -> None:
        code = make_invite("frp.example.com:20001", room_name="黑神话")
        self.assertTrue(code.startswith("CP3:"))
        lower_code = "cp3:" + code[4:]
        mixed_code = "\u200b\ufeffCp3:" + code[4:] + "\u3000"
        expected = InviteInfo("frp.example.com:20001", "黑神话")
        self.assertEqual(parse_invite(lower_code), expected)
        self.assertEqual(parse_invite(mixed_code), expected)

    def test_plain_address_requires_explicit_valid_port(self) -> None:
        self.assertEqual(
            parse_invite(make_invite("  Example.TEST:05700  ")),
            InviteInfo("example.test:5700"),
        )
        for addr in (
            "",
            "example.test",
            "example.test:",
            "example.test:0",
            "example.test:65536",
            "example.test:５７００",
            "[2001:db8::1]",
            "[2001:db8::1:5700",
        ):
            with self.subTest(addr=addr), self.assertRaises(InviteError):
                make_invite(addr)

    def test_invite_validates_encoding_body_and_size(self) -> None:
        for code in ("CP2:YWJj", "CP3:", "CP3:abc=", "CP3:YQ", "CP3:" + "a" * 8193):
            with self.subTest(prefix=code[:12], length=len(code)), self.assertRaises(InviteError):
                parse_invite(code)
        invalid_payloads: tuple[object, ...] = ([], {}, {"a": 5700}, {"a": "example.test"})
        for payload in invalid_payloads:
            with self.subTest(payload=payload), self.assertRaises(InviteError):
                parse_invite(self._coded_payload(payload))
        with self.assertRaises(InviteError):
            make_invite("a" * 8193 + ".test:5700")
        self.assertEqual(
            parse_invite(self._coded_payload({"a": "example.test:5700", "r": 1, "n": None})),
            InviteInfo("example.test:5700"),
        )

    def test_invite_fingerprint_round_trip_and_validation(self) -> None:
        fp = "a1b2c3d4" * 8
        formatted = ":".join(fp.upper()[i : i + 2] for i in range(0, len(fp), 2))
        code = make_invite("frp.example.com:20001", room_name="开黑房", cert_fp=formatted)
        parsed = parse_invite(code)
        self.assertEqual(parsed, InviteInfo("frp.example.com:20001", "开黑房", "", fp))

        # 非法指纹在编码与解析两端均须直接拒绝
        for bad_fp in ("short", "z" * 64, "ab" * 31, "00" * 33):
            with self.subTest(bad_fp=bad_fp):
                with self.assertRaises(InviteError):
                    make_invite("example.test:5700", cert_fp=bad_fp)
                with self.assertRaises(InviteError):
                    parse_invite(self._coded_payload({"a": "example.test:5700", "fp": bad_fp}))
        with self.assertRaises(InviteError):
            parse_invite(self._coded_payload({"a": "example.test:5700", "fp": 12345}))

    def test_frpc_ini_and_toml_style_entries(self) -> None:
        ini = """
            [common]
            server_addr = relay.example.test:7000
            token = 'unit-test-token'
            [coop]
            local_port = 5701
            remote_port = 65535
            [secondary]
            local_port = 5702
            remote_port = 12000
        """
        config = FrpcConfig(
            "unit-test-token",
            "",
            5701,
            65535,
            "relay.example.test:7000",
            "relay.example.test:65535",
        )
        self.assertEqual(parse_frpc_config(ini), config)
        self.assertNotIn(config.token, repr(config))

        toml = """
            serverAddr = "2001:db8::1"
            [auth]
            token = "unit-test-token"
            [[proxies]]
            name = "coop"
            remotePort = 12000
            [[proxies]]
            name = "secondary"
            localPort = 6000
        """
        # 第一条代理缺失本地端口时取默认值，不能借用第二条代理的端口。
        self.assertEqual(
            parse_frpc_config(toml),
            FrpcConfig(
                "unit-test-token", "coop", 5700, 12000, "2001:db8::1", "[2001:db8::1]:12000"
            ),
        )

    def test_frpc_rejects_missing_tunnel_info_and_defaults_invalid_ports(self) -> None:
        with self.assertRaises(InviteError):
            parse_frpc_config("serverAddr = relay.example.test\nremotePort = 65536")
        self.assertEqual(
            parse_frpc_config("name=coop\nlocalPort=0\nremotePort=６０００"),
            FrpcConfig("", "coop", 5700, 0, "", ""),
        )

    @staticmethod
    def _coded_payload(payload: object) -> str:
        return "CP3:" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
