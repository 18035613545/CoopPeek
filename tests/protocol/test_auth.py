# -*- coding: utf-8 -*-
"""验证凭据输入边界与使用临时账户表的正常生命周期。"""

import binascii
import hashlib
import hmac
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from cooppeek.core.constants import KDF_ITER_MAX, KDF_ITER_MIN, MAX_ACCOUNTS, MAX_USERNAME_LEN
from cooppeek.protocol import auth

_SALT = "ab" * 16
_NONCE = b"unit-test-nonce"


class TestAuthPrimitives(unittest.TestCase):
    def test_derivation_and_challenge_wire_format(self) -> None:
        password = "测试口令"
        user = "队友"
        key = auth.derive_dk(password, _SALT, KDF_ITER_MIN)
        self.assertEqual(
            key,
            hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(_SALT), KDF_ITER_MIN),
        )
        # 用户名长度按 UTF-8 字节计数，使用字符数会使中文用户名无法认证。
        message = b"cooppeek-auth-v3|\x00\x00\x00\x06" + user.encode() + _NONCE
        self.assertEqual(auth.challenge_mac(key, _NONCE, user), hmac.digest(key, message, "sha256"))
        self.assertNotEqual(
            auth.challenge_mac(key, _NONCE, user), auth.challenge_mac(key, _NONCE, "另一位")
        )
        self.assertNotEqual(
            auth.challenge_mac(key, _NONCE, user), auth.challenge_mac(key, b"other", user)
        )

    def test_derivation_rejects_invalid_iterations_and_salts(self) -> None:
        invalid_iterations: tuple[Any, ...] = (
            True,
            str(KDF_ITER_MIN),
            float(KDF_ITER_MIN),
            KDF_ITER_MIN - 1,
            KDF_ITER_MAX + 1,
        )
        for iterations in invalid_iterations:
            with self.subTest(iterations=iterations), self.assertRaises(ValueError):
                auth.derive_dk("测试", _SALT, iterations)
        for salt in ("", _SALT[:-1], "z" * len(_SALT), " " + _SALT[1:]):
            with self.subTest(salt=salt), self.assertRaises(ValueError):
                auth.derive_dk("测试", salt, KDF_ITER_MIN)
        self.assertTrue(auth.is_hex_str("Aa09", 4))
        self.assertFalse(auth.is_hex_str(None))

    def test_base64_round_trip_and_validation(self) -> None:
        self.assertEqual(auth.b64e(b"\xfb\xff"), "+/8=")
        self.assertEqual(auth.b64d("+/8="), b"\xfb\xff")
        self.assertEqual(auth.b64d(auth.b64e(b"")), b"")
        for text in ("+/8", "+/8=\n", "*?=="):
            with self.subTest(text=text), self.assertRaises(binascii.Error):
                auth.b64d(text)


class TestAccountStore(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "accounts.json")
        self.store = auth.AccountStore(self.path)

    def test_registration_login_and_password_change(self) -> None:
        user = "队友"
        self.assertTrue(self.store.register(" 队友 ", "初始口令")[0])
        self.assertEqual(self.store.count(), 1)
        self.assertFalse(self.store.register(user, "重复注册")[0])
        salt, iterations = self.store.challenge_for(user)
        proof = auth.challenge_mac(auth.derive_dk("初始口令", salt, iterations), _NONCE, user)
        self.assertFalse(self.store.verify_login_proof(user, _NONCE, b"")[0])
        self.assertEqual(self.store.list_users()[0][2], "")
        self.assertTrue(self.store.verify_login_proof(" 队友 ", _NONCE, proof)[0])
        stored_user, created, last_login = self.store.list_users()[0]
        self.assertEqual(stored_user, user)
        self.assertTrue(created)
        self.assertTrue(last_login)

        reopened = auth.AccountStore(self.path)
        self.assertEqual(reopened.count(), 1)
        self.assertFalse(reopened.verify_login_proof(user, _NONCE, b"")[0])
        self.assertTrue(reopened.verify_login_proof(user, _NONCE, proof)[0])
        self.assertEqual(reopened.list_users()[0][1], created)

    def test_invalid_registration_keeps_bootstrap_unused(self) -> None:
        key = "ab" * 32
        for user in (" ", "队\n友", "名" * (MAX_USERNAME_LEN + 1)):
            with self.subTest(user=user):
                self.assertFalse(self.store.register_derived(user, _SALT, key, bootstrap=True)[0])
        self.assertFalse(self.store.register_derived("队友", _SALT, key[:-1], bootstrap=True)[0])
        self.assertFalse(self.store.register("队友", "", bootstrap=True)[0])
        self.assertEqual(self.store.count(), 0)
        self.assertFalse(self.store.bootstrap_used())

        # 登记派生凭据只校验格式，因而可直接覆盖迭代次数上界。
        user = "名" * MAX_USERNAME_LEN
        self.assertTrue(
            self.store.register_derived(user, _SALT.upper(), key.upper(), KDF_ITER_MAX)[0]
        )
        self.assertEqual(self.store.challenge_for(user), (_SALT, KDF_ITER_MAX))

    def test_bootstrap_remains_closed_after_last_account_is_removed(self) -> None:
        key = "ab" * 32
        self.assertFalse(self.store.bootstrap_used())
        self.assertTrue(
            self.store.register_derived("队友甲", _SALT, key, KDF_ITER_MIN, bootstrap=True)[0]
        )
        self.assertTrue(self.store.bootstrap_used())
        self.assertFalse(self.store.register_derived("队友乙", _SALT, key, bootstrap=True)[0])
        self.assertTrue(self.store.remove("队友甲")[0])
        self.assertFalse(self.store.remove("队友甲")[0])
        reopened = auth.AccountStore(self.path)
        self.assertEqual(reopened.count(), 0)
        self.assertTrue(reopened.bootstrap_used())
        self.assertFalse(reopened.register_derived("队友乙", _SALT, key, bootstrap=True)[0])

    def test_account_cap_enforced_on_register_and_register_derived(self) -> None:
        self.assertGreaterEqual(MAX_ACCOUNTS, 64)
        self.assertEqual(self.store._max_accounts, MAX_ACCOUNTS)

        capped = auth.AccountStore(self.path, max_accounts=3)
        key = "ab" * 32
        for idx in range(3):
            ok, msg = capped.register_derived(f"user_{idx}", _SALT, key, KDF_ITER_MIN)
            self.assertTrue(ok, msg)
        self.assertEqual(capped.count(), 3)

        # 达到上限后，register_derived 与本地控制台 register 均应拒绝新增且返回明确提示
        ok_extra, msg_extra = capped.register_derived("user_overflow", _SALT, key, KDF_ITER_MIN)
        self.assertFalse(ok_extra)
        self.assertIn("上限", msg_extra)
        self.assertIn("3", msg_extra)

        ok_local, msg_local = capped.register("local_overflow", "pass1234")
        self.assertFalse(ok_local)
        self.assertIn("上限", msg_local)

        # 满表时对已存在用户名发起注册也不泄露存在性差异
        ok_dup, msg_dup = capped.register_derived("user_0", _SALT, key, KDF_ITER_MIN)
        self.assertFalse(ok_dup)
        self.assertEqual(msg_dup, msg_extra)
        self.assertEqual(capped.count(), 3)

        # 删除一个旧账号后恢复可注册
        self.assertTrue(capped.remove("user_0")[0])
        ok_after, msg_after = capped.register_derived("user_new", _SALT, key, KDF_ITER_MIN)
        self.assertTrue(ok_after, msg_after)
        self.assertEqual(capped.count(), 3)
