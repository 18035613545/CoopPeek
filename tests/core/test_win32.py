# -*- coding: utf-8 -*-
"""用替身验证 Windows API 降级和地址格式约定。"""

import base64
import ctypes
import os
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cooppeek.core import win32


class DpiTests(unittest.TestCase):
    def setUp(self):
        self.v2 = Mock(return_value=False)
        self.v1 = Mock(return_value=1)
        self.legacy = Mock(return_value=False)
        api = SimpleNamespace(
            user32=SimpleNamespace(
                SetProcessDpiAwarenessContext=self.v2, SetProcessDPIAware=self.legacy
            ),
            shcore=SimpleNamespace(SetProcessDpiAwareness=self.v1),
        )
        # 避免实际改变测试进程的 DPI 上下文，影响其他界面用例。
        with_patches = (
            patch.object(win32.ctypes, "windll", api, create=True),
            patch.object(win32.sys, "platform", "win32"),
        )
        for patcher in with_patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_non_windows_bypasses_dpi_calls(self):
        with patch.object(win32.sys, "platform", "linux"):
            self.assertFalse(win32.enable_dpi_awareness())
        self.v2.assert_not_called()
        self.v1.assert_not_called()
        self.legacy.assert_not_called()

    def test_v2_success_short_circuits_fallbacks(self):
        self.v2.return_value = True
        self.assertTrue(win32.enable_dpi_awareness())
        self.v2.assert_called_once()
        self.assertEqual(self.v2.call_args.args[0].value, ctypes.c_void_p(-4).value)
        self.v1.assert_not_called()
        self.legacy.assert_not_called()

    def test_v1_success_when_v2_is_unavailable(self):
        self.v2.side_effect = OSError
        self.v1.return_value = 0
        self.assertTrue(win32.enable_dpi_awareness())
        self.v1.assert_called_once_with(2)
        self.legacy.assert_not_called()

    def test_legacy_fallback_and_total_failure(self):
        self.legacy.return_value = 1
        self.assertTrue(win32.enable_dpi_awareness())
        self.legacy.assert_called_once_with()
        self.v1.side_effect = OSError
        self.legacy.side_effect = OSError
        self.assertFalse(win32.enable_dpi_awareness())


class DpapiTests(unittest.TestCase):
    def setUp(self):
        self.crypto = Mock()
        self.logger = Mock()
        for patcher in (
            patch.dict(sys.modules, {"win32crypt": self.crypto}),
            patch.object(win32.sys, "platform", "win32"),
            patch.object(win32, "get_logger", return_value=self.logger),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_uses_utf8_and_base64_with_no_ui_flag(self):
        text = "模拟凭据"
        blob = b"\x00\xffprotected"
        self.crypto.CryptProtectData.return_value = blob
        self.crypto.CryptUnprotectData.return_value = (None, text.encode("utf-8"))
        encrypted = win32.dpapi_encrypt(text)
        self.assertEqual(encrypted, base64.b64encode(blob).decode("ascii"))
        self.assertEqual(win32.dpapi_decrypt(encrypted), text)
        self.crypto.CryptProtectData.assert_called_once_with(
            text.encode("utf-8"), None, None, None, None, 1
        )
        self.crypto.CryptUnprotectData.assert_called_once_with(blob, None, None, None, 1)

    def test_empty_input_and_non_windows_bypass_dpapi(self):
        self.assertEqual(win32.dpapi_encrypt(""), "")
        self.assertEqual(win32.dpapi_decrypt(""), "")
        with patch.object(win32.sys, "platform", "linux"):
            self.assertEqual(win32.dpapi_encrypt("sample"), "")
            self.assertEqual(win32.dpapi_decrypt("YQ=="), "")
        self.assertEqual(self.crypto.mock_calls, [])

    def test_protect_failure_never_returns_cleartext(self):
        self.crypto.CryptProtectData.side_effect = OSError("模拟失败")
        self.assertEqual(win32.dpapi_encrypt("sample"), "")
        self.logger.warning.assert_called_once()
        self.assertNotIn("sample", str(self.logger.warning.call_args))

    def test_invalid_base64_bypasses_dpapi_and_invalid_utf8_is_rejected(self):
        self.assertEqual(win32.dpapi_decrypt("YQ==!"), "")
        self.crypto.CryptUnprotectData.assert_not_called()
        self.crypto.CryptUnprotectData.return_value = (None, b"\xff")
        self.assertEqual(win32.dpapi_decrypt("YQ=="), "")
        self.crypto.CryptUnprotectData.side_effect = OSError
        self.assertEqual(win32.dpapi_decrypt("YQ=="), "")


class RestrictFileTests(unittest.TestCase):
    def test_posix_sets_0600_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "secret.ini")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("x")
            with patch.object(win32.sys, "platform", "linux"):
                self.assertTrue(win32.restrict_file_to_current_user(target))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)

    def test_windows_sets_protected_current_user_dacl(self):
        fake_dacl = Mock()
        fake_win32api = SimpleNamespace(
            GetCurrentProcess=Mock(return_value=123),
            CloseHandle=Mock(),
        )
        fake_win32security = SimpleNamespace(
            TOKEN_QUERY=0x0008,
            TokenUser=1,
            ACL_REVISION=2,
            SE_FILE_OBJECT=1,
            DACL_SECURITY_INFORMATION=4,
            PROTECTED_DACL_SECURITY_INFORMATION=0x80000000,
            OpenProcessToken=Mock(return_value=456),
            GetTokenInformation=Mock(return_value=("USER-SID", 0)),
            ACL=Mock(return_value=fake_dacl),
            SetNamedSecurityInfo=Mock(),
        )
        fake_ntsecuritycon = SimpleNamespace(FILE_ALL_ACCESS=0x1F01FF)
        with (
            patch.object(win32.sys, "platform", "win32"),
            patch.dict(
                sys.modules,
                {
                    "win32api": fake_win32api,
                    "win32security": fake_win32security,
                    "ntsecuritycon": fake_ntsecuritycon,
                },
            ),
        ):
            self.assertTrue(win32.restrict_file_to_current_user(r"C:\Temp\frpc.ini"))
        fake_dacl.AddAccessAllowedAce.assert_called_once_with(2, 0x1F01FF, "USER-SID")
        fake_win32security.SetNamedSecurityInfo.assert_called_once_with(
            r"C:\Temp\frpc.ini",
            1,
            4 | 0x80000000,
            None,
            None,
            fake_dacl,
            None,
        )
        fake_win32api.CloseHandle.assert_called_once_with(456)

    def test_windows_acl_failure_returns_false(self):
        fake_win32api = SimpleNamespace(
            GetCurrentProcess=Mock(side_effect=OSError("acl boom")),
            CloseHandle=Mock(),
        )
        fake_win32security = SimpleNamespace(TOKEN_QUERY=0x0008, OpenProcessToken=Mock())
        fake_ntsecuritycon = SimpleNamespace(FILE_ALL_ACCESS=0x1F01FF)
        logger = Mock()
        with (
            patch.object(win32.sys, "platform", "win32"),
            patch.object(win32, "get_logger", return_value=logger),
            patch.dict(
                sys.modules,
                {
                    "win32api": fake_win32api,
                    "win32security": fake_win32security,
                    "ntsecuritycon": fake_ntsecuritycon,
                },
            ),
        ):
            self.assertFalse(win32.restrict_file_to_current_user(r"C:\Temp\frpc.ini"))
        logger.warning.assert_called_once()


class AddressTests(unittest.TestCase):
    def test_host_ipv4_and_ipv6_port_rules(self):
        for text, expected in (
            (" EXAMPLE.test ", ("EXAMPLE.test", 1234)),
            ("127.0.0.1:1", ("127.0.0.1", 1)),
            ("example.test:65535", ("example.test", 65535)),
            ("[::1]", ("::1", 1234)),
            ("[::1]:5700", ("::1", 5700)),
            ("::1", ("::1", 1234)),
            ("2001:db8::10:5700", ("2001:db8::10", 5700)),
            ("2001:db8::10:abcd", ("2001:db8::10:abcd", 1234)),
            ("[fe80::1%Eth0]:5700", ("fe80::1%Eth0", 5700)),
        ):
            with self.subTest(text=text):
                self.assertEqual(win32.parse_addr(text, default_port=1234), expected)

    def test_malformed_addresses_and_invalid_ports_are_rejected(self):
        for text in (
            "",
            ":5700",
            "host name",
            "https://example.test",
            "[::1",
            "[::1]junk",
            "[127.0.0.1]:5700",
            "bad::address",
            "[::1]:",
            "host:",
            "host:0",
            "host:+1",
            "host:65536",
            "host:００１",
            "host: 1",
            "host:000001",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                win32.parse_addr(text)
        for port in (True, 0, 65536, 1.0):
            with self.subTest(port=port), self.assertRaises(ValueError):
                win32.parse_addr("host", default_port=port)
            with self.subTest(format_port=port), self.assertRaises(ValueError):
                win32.format_addr("host", port)

    def test_canonical_address_normalizes_host_but_preserves_ipv6_zone_case(self):
        for source, expected in (
            ("Example.TEST:05700", "example.test:5700"),
            ("[FE80:0:0::1%Eth0]:5700", "[fe80::1%Eth0]:5700"),
            ("192.0.2.1", "192.0.2.1:5700"),
        ):
            with self.subTest(source=source):
                self.assertEqual(win32.canonical_addr(source), expected)
                self.assertEqual(win32.canonical_addr(expected), expected)
        self.assertEqual(win32.format_addr("[::1]", 5700), "[::1]:5700")

    def test_ipv4_mapped_ipv6_forms_canonicalize_together_but_remain_ipv6(self):
        # 不同 Python 版本的压缩地址表示可能不同，只要求等价写法归一。
        mapped = win32.canonical_addr("[::ffff:192.0.2.1]")
        self.assertEqual(mapped, win32.canonical_addr("[::ffff:c000:201]"))
        self.assertNotEqual(mapped, win32.canonical_addr("192.0.2.1"))
