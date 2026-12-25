# -*- coding: utf-8 -*-
"""仅转换剪贴板文本，不为邀请写入配置或传输隧道凭据。"""

import base64
import binascii
import json
import re
from dataclasses import dataclass, field

from cooppeek.core.constants import APP_NAME_EN, ROOM_MEMBER_NAME_MAX
from cooppeek.core.win32 import _split_addr, canonical_addr, format_addr, parse_addr
from cooppeek.protocol.tls import normalize_fingerprint

INVITE_PREFIX = "CP3:"
_INVISIBLE = str.maketrans("", "", "﻿​‌‍　")
_B64URL = re.compile(r"[A-Za-z0-9_-]+")
_MAX_INVITE_BODY = 8192


class InviteError(ValueError):
    """提供可直接显示的输入错误，不回显可能含凭据的配置原文。"""


@dataclass(frozen=True)
class FrpcConfig:
    token: str = field(repr=False)
    tunnel_ids: str
    local_port: int
    remote_port: int
    server_addr: str
    public_addr: str


@dataclass(frozen=True)
class InviteInfo:
    addr: str
    room_name: str = ""
    display_name: str = ""
    cert_fp: str = ""


def _clean(text: str) -> str:
    # 网页/记事本复制的零宽字符会让合法 key 或前缀无法识别。
    return text.translate(_INVISIBLE).strip() if isinstance(text, str) else ""


def _port(text: str, fallback: int) -> int:
    if text.isascii() and text.isdecimal() and len(text) <= 5 and 1 <= int(text) <= 65535:
        return int(text)
    return fallback


def _sections(text: str) -> list[tuple[str, dict[str, str]]]:
    sections: list[tuple[str, dict[str, str]]] = [("", {})]
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            sections.append((line.strip("[]").strip().lower(), {}))
        else:
            key, sep, value = line.partition("=")
            value = value.strip()
            if sep and key.strip():
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                sections[-1][1][key.strip().lower()] = value
    return sections


def _get(row: dict[str, str], *names: str) -> str:
    return next((row[name] for name in names if row.get(name)), "")


def parse_frpc_config(text: str) -> FrpcConfig:
    sections = _sections(_clean(text))
    common: dict[str, str] = {}
    proxy: dict[str, str] | None = None
    for label, row in sections:
        if label == "auth":
            if row.get("token"):
                common["auth.token"] = row["token"]
        elif label in ("", "common"):
            common.update(row)
        elif proxy is None and (
            label == "proxies"
            or any(
                name in row
                for name in (
                    "remote_port",
                    "remoteport",
                    "local_port",
                    "localport",
                    "name",
                    "tunnel_id",
                )
            )
        ):
            # 从同一条代理记录取全部端口，不能把两个代理拼成一个公网地址。
            proxy = row
    entry = proxy if proxy is not None else common
    token = _get(common, "auth.token", "token")
    tunnel = _get(entry, "name", "tunnel_id", "tunnel")
    local = _port(_get(entry, "local_port", "localport"), 5700)
    remote = _port(_get(entry, "remote_port", "remoteport"), 0)
    server = _get(common, "server_addr", "serveraddr", "server")
    public = ""
    if server and remote:
        try:
            # frp 的 serverAddr 可直接是 IPv6 字面量；其服务端口不等于转发端口。
            from ipaddress import IPv6Address

            try:
                host = str(IPv6Address(server))
            except ValueError:
                host, _ = parse_addr(server)
            public = format_addr(host, remote)
        except ValueError:
            pass
    if not any((token, tunnel, remote)):
        raise InviteError("未找到可用隧道信息，需要 token、隧道名或远端端口")
    return FrpcConfig(token, tunnel, local, remote, server, public)


def _explicit_addr(addr: str) -> str:
    try:
        _, port = _split_addr(addr)
        if port is None:
            raise ValueError
        return canonical_addr(addr)
    except ValueError:
        raise InviteError("地址无效，必须包含主机和有效端口；IPv6 建议使用方括号") from None


def _label(value: object) -> str:
    return value.strip()[:ROOM_MEMBER_NAME_MAX] if isinstance(value, str) else ""


def _parse_fp(value: object) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise InviteError("邀请码中的证书指纹无效")
    try:
        return normalize_fingerprint(_clean(value))
    except ValueError:
        raise InviteError("邀请码中的证书指纹无效") from None


def make_invite(
    addr: str,
    room_name: str = "",
    display_name: str = "",
    cert_fp: str = "",
) -> str:
    payload = {"a": _explicit_addr(_clean(addr))}
    for key, value in (("r", room_name), ("n", display_name)):
        if value:
            payload[key] = _label(value)
    fp = _parse_fp(cert_fp)
    if fp:
        payload["fp"] = fp
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("ascii"))
    if len(body.rstrip(b"=")) > _MAX_INVITE_BODY:
        raise InviteError("邀请码内容过长")
    return INVITE_PREFIX + body.decode("ascii").rstrip("=")


def parse_invite(text: str) -> InviteInfo:
    clean = _clean(text)
    if not clean.upper().startswith(INVITE_PREFIX):
        raise InviteError("这不是 %s 邀请码（应以 %s 开头）" % (APP_NAME_EN, INVITE_PREFIX))
    body = clean[len(INVITE_PREFIX) :]
    if len(body) > _MAX_INVITE_BODY or not _B64URL.fullmatch(body):
        raise InviteError("邀请码不是合法的编码")
    try:
        raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, RecursionError):
        raise InviteError("邀请码已损坏，内容无法解析") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("a"), str):
        raise InviteError("邀请码里没有地址")
    return InviteInfo(
        _explicit_addr(payload["a"]),
        _label(payload.get("r")),
        _label(payload.get("n")),
        _parse_fp(payload.get("fp")),
    )
