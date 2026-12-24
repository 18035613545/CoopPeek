# -*- coding: utf-8 -*-
"""隔离 Windows 专用能力，并统一两端连接地址的歧义规则。"""

import base64
import ctypes
import ipaddress
import os
import sys

from cooppeek.core.logging import get_logger


def enable_dpi_awareness() -> bool:
    """应在创建窗口前调用；成功不代表进程最终处于 PerMonitorV2。"""
    if sys.platform != "win32":
        return False
    try:
        api = ctypes.windll.user32.SetProcessDpiAwarenessContext
        api.argtypes = [ctypes.c_void_p]
        api.restype = ctypes.c_bool
        if api(ctypes.c_void_p(-4)):
            return True
    except Exception:
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
            return True
    except Exception:
        pass
    try:
        return bool(ctypes.windll.user32.SetProcessDPIAware())
    except Exception:
        return False


def dpapi_encrypt(plaintext: str) -> str:
    """无 DPAPI 时返回空串，绝不回退到明文。"""
    if sys.platform != "win32" or not plaintext:
        return ""
    try:
        import win32crypt

        blob = win32crypt.CryptProtectData(plaintext.encode("utf-8"), None, None, None, None, 1)
        return base64.b64encode(blob).decode("ascii")
    except Exception:
        get_logger().warning("DPAPI 加密不可用，本次不保存凭据")
        return ""


def dpapi_decrypt(ciphertext_b64: str) -> str:
    if sys.platform != "win32" or not ciphertext_b64:
        return ""
    try:
        import win32crypt

        blob = base64.b64decode(ciphertext_b64, validate=True)
        _, data = win32crypt.CryptUnprotectData(blob, None, None, None, 1)
        return bytes(data).decode("utf-8")
    except Exception:
        return ""


def restrict_file_to_current_user(path: str) -> bool:
    """收紧凭据临时文件权限：POSIX 设为 0o600，Windows 设为仅当前用户可访问的受保护 DACL。"""
    if not path:
        return False
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
            return True
        except OSError as exc:
            get_logger().warning("收紧文件权限失败 %s：%s", path, exc)
            return False
    try:
        import ntsecuritycon as con
        import win32api
        import win32security

        token_handle = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(),
            win32security.TOKEN_QUERY,
        )
        try:
            user_sid = win32security.GetTokenInformation(
                token_handle,
                win32security.TokenUser,
            )[0]
        finally:
            win32api.CloseHandle(token_handle)
        dacl = win32security.ACL()
        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION,
            con.FILE_ALL_ACCESS,
            user_sid,
        )
        win32security.SetNamedSecurityInfo(
            path,
            win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION
            | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            dacl,
            None,
        )
        return True
    except Exception as exc:
        get_logger().warning("设置 Windows 文件 ACL 失败 %s：%s", path, exc)
        return False


def _ipv6(text: str) -> bool:
    try:
        ipaddress.IPv6Address(text)
        return True
    except ValueError:
        return False


def _split_addr(addr_str: str) -> tuple[str, str | None]:
    """端口存在性与解析共用同一口径，避免把裸 IPv6 误做成有端口的邀请码。"""
    addr = addr_str.strip()
    if addr.startswith("["):
        host, end, rest = addr[1:].partition("]")
        if not end or not _ipv6(host) or (rest and not rest.startswith(":")):
            raise ValueError("IPv6 方括号地址无效：%s" % addr)
        port = rest[1:] if rest else None
    elif addr.count(":") > 1:
        head, _, tail = addr.rpartition(":")
        # 裸 IPv6 只在最后一段是十进制且前缀本身合法时解释为显式端口。
        if tail.isascii() and tail.isdecimal() and _ipv6(head):
            host, port = head, tail
        elif _ipv6(addr):
            host, port = addr, None
        else:
            raise ValueError("IPv6 地址无效：%s" % addr)
    else:
        host, sep, suffix = addr.partition(":")
        port = suffix if sep else None
    if not host or any(c.isspace() or not c.isprintable() or c in "[]/\\=@?#" for c in host):
        raise ValueError("地址缺少有效主机")
    return host, port


def _port_number(port: str | int) -> int:
    if isinstance(port, str):
        if not (port.isascii() and port.isdecimal() and len(port) <= 5):
            raise ValueError("端口必须为十进制且在 1~65535 范围内")
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("端口必须在 1~65535 范围内")
    return port


def parse_addr(addr_str: str, default_port: int = 5700) -> tuple[str, int]:
    host, port = _split_addr(addr_str)
    return host, _port_number(default_port if port is None else port)


def format_addr(host: str, port: int) -> str:
    port = _port_number(port)
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return "[%s]:%d" % (host, port) if ":" in host else "%s:%d" % (host, port)


def canonical_addr(addr_str: str, default_port: int = 5700) -> str:
    """不查 DNS；保留 IPv4/IPv6 的区别，规范主机字符串与端口以便去重。"""
    host, port = parse_addr(addr_str, default_port)
    if ":" in host:
        address, sep, zone = host.partition("%")
        ipv6 = ipaddress.IPv6Address(address)
        mapped = ipv6.ipv4_mapped
        # 映射地址的默认字符串形态随 Python 版本变化，固定为十六进制便于去重。
        if mapped is None:
            host = ipv6.compressed
        else:
            bits = int(mapped)
            host = "::ffff:%x:%x" % (bits >> 16, bits & 0xFFFF)
        host += sep + zone
    else:
        host = host.lower()
    return format_addr(host, port)
