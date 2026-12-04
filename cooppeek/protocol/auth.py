# -*- coding: utf-8 -*-
"""挑战应答与账户事务独立于网络，避免口令和界面状态进入协议。"""

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any, TypeGuard

from cooppeek.core.config import (
    _archive_corrupt,
    _read_json_object,
    _write_json_locked,
    acquire_file_lock,
    release_file_lock,
)
from cooppeek.core.constants import (
    KDF_ITER_MAX,
    KDF_ITER_MIN,
    KDF_SALT_HEX_LEN,
    MAX_USERNAME_LEN,
    PBKDF2_ITERATIONS,
)
from cooppeek.core.logging import get_logger
from cooppeek.core.paths import accounts_path

_AUTH_ERROR = "用户名或密码错误"
_WRITE_ERROR = "无法写入账户文件，改动未生效"
_DUMMY_SECRET = secrets.token_bytes(32)
UserTable = dict[str, Any]
Result = tuple[bool, str]


def is_hex_str(text: Any, length: int | None = None) -> TypeGuard[str]:
    return (isinstance(text, str) and bool(text) and (length is None or len(text) == length)
            and all(c in "0123456789abcdefABCDEF" for c in text))


def _valid_iter(iterations: Any) -> TypeGuard[int]:
    return type(iterations) is int and KDF_ITER_MIN <= iterations <= KDF_ITER_MAX


def derive_dk(password: str, salt_hex: str, iterations: int = PBKDF2_ITERATIONS) -> bytes:
    if not _valid_iter(iterations):
        raise ValueError("KDF 迭代次数必须为 %d~%d 的整数" % (KDF_ITER_MIN, KDF_ITER_MAX))
    if not is_hex_str(salt_hex, KDF_SALT_HEX_LEN):
        raise ValueError("盐必须为 %d 位十六进制字符串" % KDF_SALT_HEX_LEN)
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iterations)


def challenge_mac(dk: bytes, nonce: bytes, user: str = "") -> bytes:
    # 长度前缀使可变长度用户名与 nonce 的边界唯一，不受分隔字符影响。
    name = user.encode("utf-8", "replace")
    return hmac.digest(dk, b"cooppeek-auth-v3|" + len(name).to_bytes(4, "big") + name + nonce, "sha256")


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


def _record_fields(record: Any) -> tuple[str, str, int] | None:
    if not isinstance(record, dict):
        return None
    salt, digest, iterations = record.get("salt"), record.get("hash"), record.get("iter")
    if is_hex_str(salt, KDF_SALT_HEX_LEN) and is_hex_str(digest, 64) and _valid_iter(iterations):
        return salt, digest, iterations
    return None


def _valid_user(user: str) -> bool:
    return 0 < len(user) <= MAX_USERNAME_LEN and user.isprintable()


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class AccountStore:
    """不持有可陈旧的授权快照；每次提交都在 OS 锁下重读最新表。"""

    def __init__(self, path: str | None = None) -> None:
        self._path = accounts_path() if path is None else path
        self._marker = self._path + ".bootstrap-used"
        self._lock = threading.Lock()
        self._initialize()

    def _read_disk(self) -> UserTable:
        try:
            data = _read_json_object(self._path)
        except FileNotFoundError:
            return {}
        users = data.get("users")
        if not isinstance(users, dict):
            raise ValueError("账户表 users 不是对象")
        return users

    def _read_for_display_or_auth(self) -> UserTable:
        try:
            return self._read_disk()
        except (OSError, ValueError, RecursionError):
            return {}

    def _marker_exists(self) -> bool:
        try:
            os.stat(self._marker)
            return True
        except FileNotFoundError:
            return False

    def _mark_used(self) -> None:
        try:
            with open(self._marker, "x", encoding="utf-8") as stream:
                stream.write(_stamp())
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            pass

    def _initialize(self) -> None:
        fd = acquire_file_lock(self._path)
        if fd is None:
            get_logger().warning("初始化账户表未取得文件锁，未修改账户文件")
            return
        try:
            try:
                if self._read_disk():
                    self._mark_used()
            except (ValueError, RecursionError):
                # 损坏表可能曾有账户；恢复为空表也不能重新开放 bootstrap。
                self._mark_used()
                backup = _archive_corrupt(self._path)
                get_logger().warning("账户表损坏，原文件已留存为 %s", os.path.basename(backup))
                _write_json_locked(self._path, {"users": {}})
        except OSError as exc:
            get_logger().warning("账户表初始化失败，拒绝无保护写入：%s", exc)
        finally:
            release_file_lock(self._path, fd)

    def _mutate(self, change: Callable[[UserTable], Result], *, bootstrap: bool = False) -> Result:
        with self._lock:
            fd = acquire_file_lock(self._path)
            if fd is None:
                get_logger().warning("未取得账户文件锁，本次写盘已放弃")
                return False, _WRITE_ERROR
            try:
                users = self._read_disk()
                had_users = bool(users)
                if bootstrap and (had_users or self._marker_exists()):
                    return False, "自助注册已关闭"
                ok, message = change(users)
                if not ok:
                    return ok, message
                # 标记先于账户提交（也先于删除最后一个账户）。中途异常时宁可关闭自助注册。
                if had_users or users:
                    self._mark_used()
                _write_json_locked(self._path, {"users": users})
                return ok, message
            except (OSError, ValueError, TypeError, RecursionError) as exc:
                get_logger().warning("账户文件读改写失败：%s", exc)
                return False, _WRITE_ERROR
            finally:
                release_file_lock(self._path, fd)

    def count(self) -> int:
        return len(self._read_for_display_or_auth())

    def bootstrap_used(self) -> bool:
        try:
            return self._marker_exists() or bool(self._read_disk())
        except (OSError, ValueError, RecursionError):
            return True

    def list_users(self) -> list[tuple[str, str, str]]:
        rows = []
        for user, record in self._read_for_display_or_auth().items():
            created = record.get("created") if isinstance(record, dict) else None
            last = record.get("last_login") if isinstance(record, dict) else None
            rows.append((user, created if isinstance(created, str) else "",
                         last if isinstance(last, str) else ""))
        return sorted(rows, key=lambda row: (row[1], row[0]))

    def challenge_for(self, user: str) -> tuple[str, int]:
        user = user.strip()
        fields = _record_fields(self._read_for_display_or_auth().get(user))
        # 缺失与损坏行下发同形态、同进程内稳定的伪盐；重复探测不会只让假盐变化。
        fake = hmac.digest(_DUMMY_SECRET, user.encode("utf-8", "replace"), "sha256")
        if fields is None:
            return fake[:KDF_SALT_HEX_LEN // 2].hex(), PBKDF2_ITERATIONS
        return fields[0], fields[2]

    def verify_login_proof(self, user: str, nonce: bytes, proof: bytes) -> Result:
        user = user.strip()
        fields = _record_fields(self._read_for_display_or_auth().get(user))
        key = bytes.fromhex(fields[1]) if fields else _DUMMY_SECRET
        expected = challenge_mac(key, nonce, user)
        valid_proof = isinstance(proof, bytes) and len(proof) == len(expected)
        matched = hmac.compare_digest(expected, proof if valid_proof else bytes(len(expected)))
        if not (matched and valid_proof and fields is not None):
            return False, _AUTH_ERROR

        def touch(users: UserTable) -> Result:
            # 已更换的账户不继承旧挑战的登录时间；统计写入失败不改变认证结果。
            if _record_fields(users.get(user)) != fields:
                return False, "账户已变更"
            users[user]["last_login"] = _stamp()
            return True, ""

        self._mutate(touch)
        return True, "登录成功"

    def register(self, user: str, password: str, *, bootstrap: bool = False) -> Result:
        user = user.strip()
        if not _valid_user(user) or not password:
            return False, "用户名或密码无效"
        # 高开销的派生不占用文件锁，也不阻塞其他账户的更新。
        salt = secrets.token_hex(KDF_SALT_HEX_LEN // 2)
        try:
            dk = derive_dk(password, salt, PBKDF2_ITERATIONS).hex()
        except ValueError:
            return False, "密码格式无效"
        return self.register_derived(user, salt, dk, bootstrap=bootstrap)

    def register_derived(self, user: str, salt_hex: str, dk_hex: str,
                         iterations: int = PBKDF2_ITERATIONS, *, bootstrap: bool = False) -> Result:
        user = user.strip()
        if not _valid_user(user):
            return False, "用户名无效（最多 %d 字符）" % MAX_USERNAME_LEN
        if not (is_hex_str(salt_hex, KDF_SALT_HEX_LEN) and is_hex_str(dk_hex, 64)
                and _valid_iter(iterations)):
            return False, "派生凭据格式无效"

        def insert(users: UserTable) -> Result:
            if user in users:
                return False, "用户名已存在"
            users[user] = {"salt": salt_hex.lower(), "hash": dk_hex.lower(), "iter": iterations,
                           "created": _stamp()}
            return True, "注册成功"

        return self._mutate(insert, bootstrap=bootstrap)

    def remove(self, user: str) -> Result:
        user = user.strip()

        def delete(users: UserTable) -> Result:
            if user not in users:
                return False, "账号不存在"
            del users[user]
            return True, "删除成功"

        return self._mutate(delete)

    def set_password(self, user: str, password: str) -> Result:
        user = user.strip()
        if not _valid_user(user) or not password:
            return False, "用户名或密码无效"
        salt = secrets.token_hex(KDF_SALT_HEX_LEN // 2)
        try:
            dk = derive_dk(password, salt, PBKDF2_ITERATIONS).hex()
        except ValueError:
            return False, "密码格式无效"

        def change(users: UserTable) -> Result:
            if user not in users:
                return False, "账号不存在"
            record = users[user]
            metadata = record if isinstance(record, dict) else {"created": _stamp()}
            users[user] = dict(metadata, salt=salt, hash=dk, iter=PBKDF2_ITERATIONS)
            return True, "修改成功"

        return self._mutate(change)
