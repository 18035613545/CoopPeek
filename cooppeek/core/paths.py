# -*- coding: utf-8 -*-
"""让两端共享可写数据目录，同时保留安装根下外部程序的查找入口。"""

import os
import sys
import tempfile
import threading
from pathlib import Path

from cooppeek.core.constants import APP_ID

_cache_lock = threading.Lock()
_cached_dir: str | None = None


def exe_dir() -> str:
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).parent)
    return str(Path(__file__).resolve().parents[2])


def app_dirs() -> list[str]:
    base = exe_dir()
    parent = os.path.dirname(base)
    return [base, parent] if getattr(sys, "frozen", False) and parent != base else [base]


def find_bundled_asset(filename: str) -> str | None:
    """按 _MEIPASS -> exe_dir -> 仓库根顺序查找 assets/<filename>。"""
    candidates: list[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if isinstance(meipass, str) and meipass:
        candidates.append(os.path.join(meipass, "assets", filename))
    candidates.append(os.path.join(exe_dir(), "assets", filename))
    pkg_root = str(Path(__file__).resolve().parents[2])
    candidates.append(os.path.join(pkg_root, "assets", filename))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def probe_writable(directory: str) -> bool:
    probe = os.path.join(directory, ".wprobe_%d_%d" % (os.getpid(), threading.get_ident()))
    try:
        os.makedirs(directory, exist_ok=True)
        with open(probe, "xb") as stream:
            try:
                stream.write(b"x")
                stream.flush()
            finally:
                # Windows 不允许删除自身仍打开的探针，先关闭再尝试清理。
                stream.close()
                try:
                    os.unlink(probe)
                except OSError:
                    pass
        return True
    except (OSError, ValueError):
        return False


def _default_candidates() -> list[str]:
    local = os.environ.get("LOCALAPPDATA")
    choices = [os.path.join(local, APP_ID)] if local else []
    if getattr(sys, "frozen", False):
        choices.append(exe_dir())
    else:
        choices.insert(0, exe_dir())
    try:
        choices.append(os.path.join(tempfile.gettempdir(), APP_ID))
    except OSError:
        pass
    return choices


def data_dir(candidates: list[str] | None = None) -> str | None:
    """注入候选不污染缓存；失败不缓存，以便权限恢复后重试。"""
    global _cached_dir
    if candidates is not None:
        return next((d for d in candidates if d and probe_writable(d)), None)
    with _cache_lock:
        if _cached_dir is None:
            _cached_dir = data_dir(_default_candidates())
        return _cached_dir


def reset_data_dir_cache() -> None:
    global _cached_dir
    with _cache_lock:
        _cached_dir = None


def config_path() -> str:
    return os.path.join(data_dir() or exe_dir(), "config.json")


def accounts_path() -> str:
    return os.path.join(data_dir() or exe_dir(), "accounts.json")


def certs_dir() -> str:
    """主机 TLS 证书与私钥存储目录（位于共享数据目录下，已被 .gitignore 排除）。"""
    return os.path.join(data_dir() or exe_dir(), "certs")


def host_cert_path() -> str:
    return os.path.join(certs_dir(), "host.crt")


def host_key_path() -> str:
    return os.path.join(certs_dir(), "host.key")


def logs_dir() -> str | None:
    base = data_dir()
    choices = [os.path.join(base, "logs")] if base else []
    choices.append(os.path.join(exe_dir(), "logs"))
    try:
        choices.append(os.path.join(tempfile.gettempdir(), "%s-logs" % APP_ID))
    except OSError:
        pass
    return data_dir(choices)
