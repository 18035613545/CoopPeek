# -*- coding: utf-8 -*-
"""以同一事务边界保护首建、损坏恢复和共享配置写入。"""

import copy
import json
import math
import os
import sys
import threading
import time
from typing import Any

from cooppeek.core.constants import CONFIG_VERSION, DEFAULT_CONFIG, REGISTER_POLICIES
from cooppeek.core.logging import get_logger
from cooppeek.core.paths import config_path
from cooppeek.core.win32 import dpapi_decrypt, dpapi_encrypt

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

_config_lock = threading.Lock()


def acquire_file_lock(path: str, timeout: float = 2.0) -> int | None:
    """保留锁文件；由内核在句柄关闭或进程退出时释放，而不是按时间抢锁。"""
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    except (OSError, ValueError):
        return None
    acquired = False
    try:
        while True:
            try:
                if sys.platform == "win32":
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                return fd
            except OSError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                time.sleep(min(0.05, remaining))
    finally:
        if not acquired:
            os.close(fd)


def release_file_lock(path: str, fd: int | None) -> None:
    # 关闭句柄即释放 OS 锁，且不能删除路径，否则并发写者可能锁到另一份文件。
    if fd is not None:
        if sys.platform == "win32":
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError as exc:
            get_logger().warning("释放文件锁失败 %s：%s", path, exc)


def cfg_section(cfg: Any, key: str, default: dict[str, Any] | None = None) -> dict[str, Any]:
    value = cfg.get(key) if isinstance(cfg, dict) else None
    if isinstance(value, dict):
        return value
    if value is not None:
        get_logger().warning("配置节 %s 不是对象，按默认值处理", key)
    return copy.deepcopy(default) if default is not None else {}


def ensure_cfg_section(
    cfg: dict[str, Any], key: str, default: dict[str, Any] | None = None
) -> dict[str, Any]:
    """读取并确保嵌套配置节挂载在父字典中（供写路径使用）。"""
    section = cfg_section(cfg, key, default)
    if isinstance(cfg, dict) and cfg.get(key) is not section:
        cfg[key] = section
    return section


def safe_int(
    value: Any,
    default: int,
    lo: int | None = None,
    hi: int | None = None,
    warn: bool = True,
    clamp: bool = True,
) -> int:
    try:
        if isinstance(value, bool):
            raise ValueError
        out = int(value)
        if not clamp and ((lo is not None and out < lo) or (hi is not None and out > hi)):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        if warn:
            get_logger().warning("配置整数非法或越界，回退默认值 %d", default)
        return default
    if lo is not None:
        out = max(lo, out)
    if hi is not None:
        out = min(hi, out)
    return out


def safe_float(
    value: Any, default: float, lo: float | None = None, hi: float | None = None, warn: bool = True
) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        out = float(value)
        if not math.isfinite(out):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        if warn:
            get_logger().warning("配置数值非法，回退默认值 %g", default)
        out = default
    if lo is not None:
        out = max(lo, out)
    if hi is not None:
        out = min(hi, out)
    return out


def normalize_region(region: Any) -> dict[str, int] | None:
    if region is None:
        return None
    try:
        if not isinstance(region, dict):
            raise ValueError
        out = {}
        for key in ("left", "top", "width", "height"):
            value = region[key]
            if isinstance(value, bool):
                raise ValueError
            out[key] = int(value)
        # 副屏可能在主屏左侧或上方，只约束宽高。
        if out["width"] > 0 and out["height"] > 0:
            return out
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    get_logger().warning("采集区域配置无效，按全屏处理")
    return None


def register_policy(auth_cfg: Any) -> str:
    raw = auth_cfg.get("allow_register", "bootstrap") if isinstance(auth_cfg, dict) else None
    if isinstance(raw, str) and raw in REGISTER_POLICIES:
        return raw
    get_logger().warning("注册策略非法，已关闭自助注册")
    return "closed"


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if value is None and key in out:
            continue
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def normalize_dict_sections(base: dict[str, Any], out: dict[str, Any], prefix: str = "") -> None:
    for key, default in base.items():
        if not isinstance(default, dict):
            continue
        label = "%s.%s" % (prefix, key) if prefix else key
        section = out.get(key)
        if isinstance(section, dict):
            normalize_dict_sections(default, section, label)
        else:
            get_logger().warning("配置节 %s 不是对象，整体回退默认值", label)
            out[key] = copy.deepcopy(default)


def _read_json_object(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as stream:
        obj = json.load(stream)
    if not isinstance(obj, dict):
        raise ValueError("JSON 顶层不是对象")
    return obj


def _replace_retry(src: str, dst: str) -> None:
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def _write_json_locked(path: str, obj: dict[str, Any]) -> None:
    """调用者负责并发策略；失败也不能留下含凭据的临时文件。"""
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(obj, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _replace_retry(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        except OSError as exc:
            get_logger().warning("无法清理临时文件 %s：%s", tmp, exc)


def _archive_corrupt(path: str) -> str:
    backup = "%s.corrupt-%d" % (path, time.time_ns())
    _replace_retry(path, backup)
    return backup


def _load_or_repair(path: str) -> dict[str, Any]:
    with _config_lock:
        fd = acquire_file_lock(path)
        if fd is None:
            get_logger().warning("未取得配置锁，本次仅使用默认配置")
            return {}
        try:
            # 加锁后重读，避免首建或恢复时覆盖另一实例刚写入的版本。
            try:
                return _read_json_object(path)
            except FileNotFoundError:
                pass
            except (ValueError, RecursionError):
                backup = _archive_corrupt(path)
                get_logger().warning("配置损坏，原文件已留存为 %s", os.path.basename(backup))
            _write_json_locked(path, DEFAULT_CONFIG)
        except OSError as exc:
            get_logger().warning("无法读取或修复配置，本次使用默认配置：%s", exc)
        finally:
            release_file_lock(path, fd)
    return {}


def load_config(path: str | None = None) -> dict[str, Any]:
    path = config_path() if path is None else path
    try:
        raw = _read_json_object(path)
    except (FileNotFoundError, ValueError, RecursionError):
        raw = _load_or_repair(path)
    except OSError as exc:
        get_logger().warning("配置读取失败，本次使用默认配置：%s", exc)
        raw = {}
    out = deep_merge(DEFAULT_CONFIG, raw)
    normalize_dict_sections(DEFAULT_CONFIG, out)
    out["config_version"] = CONFIG_VERSION
    auth = out["host"]["auth"]
    # 无效准入开关不能靠 Python 真值隐式关闭认证。
    if type(auth.get("enabled")) is not bool:
        auth["enabled"] = True
    auth["allow_register"] = register_policy(auth)
    if out["update_check"].get("enabled") is not True:
        out["update_check"]["enabled"] = False
    return out


def decrypt_frp_token(frp_cfg: Any) -> str:
    """读取 host.frp 访问密钥：优先解密 DPAPI 密文 token_enc，兼容历史明文 token。"""
    if not isinstance(frp_cfg, dict):
        return ""
    enc = frp_cfg.get("token_enc")
    if isinstance(enc, str) and enc.strip():
        plain = dpapi_decrypt(enc.strip()).strip()
        if plain:
            return plain
    raw = frp_cfg.get("token")
    return raw.strip() if isinstance(raw, str) else ""


def store_frp_token(frp_cfg: dict[str, Any], token: str) -> bool:
    """写入 host.frp 访问密钥：Windows 下使用 DPAPI 加密进 token_enc 并清空明文 token。

    返回值表示凭据是否已安全就绪可供持久化（空串清空或 DPAPI 加密成功返回 True；
    DPAPI 不可用时仅保留内存供本次运行使用并返回 False，落盘时绝不写明文）。
    """
    cleaned = token.strip()
    if not cleaned:
        frp_cfg["token"] = ""
        frp_cfg["token_enc"] = ""
        return True
    enc = dpapi_encrypt(cleaned)
    if enc:
        frp_cfg["token_enc"] = enc
        frp_cfg["token"] = ""
        return True
    frp_cfg["token"] = cleaned
    frp_cfg["token_enc"] = ""
    return False


def _prepare_config_for_disk(out: dict[str, Any]) -> dict[str, Any]:
    """写盘前确保 host.frp.token 永不以明文落盘；有 DPAPI 时自动迁移至 token_enc。"""
    host = out.get("host")
    if not isinstance(host, dict):
        return out
    frp = host.get("frp")
    if not isinstance(frp, dict):
        return out
    raw_token = frp.get("token")
    if not isinstance(raw_token, str) or not raw_token:
        return out
    disk_out = dict(out)
    disk_host = dict(host)
    disk_frp = dict(frp)
    cleaned = raw_token.strip()
    if cleaned:
        enc = dpapi_encrypt(cleaned)
        if enc:
            disk_frp["token_enc"] = enc
        else:
            get_logger().warning("DPAPI 不可用，已阻止将 host.frp.token 以明文写入配置文件")
    disk_frp["token"] = ""
    disk_host["frp"] = disk_frp
    disk_out["host"] = disk_host
    return disk_out


def save_config(cfg: dict[str, Any], section: str | None = None, path: str | None = None) -> bool:
    path = config_path() if path is None else path
    with _config_lock:
        fd = acquire_file_lock(path)
        if fd is None:
            get_logger().warning("未取得配置锁，本次写盘已放弃")
            return False
        try:
            if section is None:
                out = dict(cfg)
            else:
                if section not in cfg:
                    return False
                try:
                    out = _read_json_object(path)
                except FileNotFoundError:
                    out = copy.deepcopy(DEFAULT_CONFIG)
                out[section] = cfg[section]
            out["config_version"] = CONFIG_VERSION
            _write_json_locked(path, _prepare_config_for_disk(out))
            return True
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            get_logger().warning("配置读基线或写入失败，未保存改动：%s", exc)
            return False
        finally:
            release_file_lock(path, fd)


class DebouncedConfigSaver:
    """为每个节保留最新快照，串行落盘，避免已取消的定时器回写旧值。"""

    def __init__(self, delay: float = 0.3, path: str | None = None) -> None:
        self._delay = delay
        self._path = path
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._generation = 0
        self._pending: dict[str | None, dict[str, Any]] = {}

    def _disarm(self) -> None:
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def schedule(self, cfg: dict[str, Any], section: str | None = None) -> None:
        with self._lock:
            if section is None:
                self._pending.clear()
            self._pending[section] = copy.deepcopy(cfg)
            self._disarm()
            timer = threading.Timer(self._delay, self._fire, (self._generation,))
            timer.daemon = True
            self._timer = timer
            timer.start()

    def _save_pending(self) -> bool:
        ok = True
        for section, cfg in self._pending.items():
            if not save_config(cfg, section, self._path):
                ok = False
        self._pending.clear()
        return ok

    def _fire(self, generation: int) -> None:
        with self._lock:
            if generation == self._generation:
                self._timer = None
                self._save_pending()

    def flush(self) -> bool:
        with self._lock:
            self._disarm()
            return self._save_pending()

    def cancel(self) -> None:
        with self._lock:
            self._disarm()
            self._pending.clear()
