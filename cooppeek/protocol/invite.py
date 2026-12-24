# -*- coding: utf-8 -*-
"""仅转换剪贴板文本，不为邀请写入配置或传输隧道凭据。"""

import base64
import binascii
import json
import re
from dataclasses import dataclass

from cooppeek.core.constants import APP_NAME_EN, ROOM_MEMBER_NAME_MAX
from cooppeek.core.win32 import _split_addr, canonical_addr
from cooppeek.protocol.tls import normalize_fingerprint

INVITE_PREFIX = "CP3:"
_INVISIBLE = str.maketrans("", "", "﻿​‌‍　")
_B64URL = re.compile(r"[A-Za-z0-9_-]+")
_MAX_INVITE_BODY = 8192


class InviteError(ValueError):
    """提供可直接显示的输入错误，不回显可能含凭据的配置原文。"""


@dataclass(frozen=True)
class InviteInfo:
    addr: str
    room_name: str = ""
    display_name: str = ""
    cert_fp: str = ""


def _clean(text: str) -> str:
    # 网页/记事本复制的零宽字符会让合法 key 或前缀无法识别。
    return text.translate(_INVISIBLE).strip() if isinstance(text, str) else ""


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
    if not clean.startswith(INVITE_PREFIX):
        raise InviteError("这不是 %s 邀请码（应以 %s 开头）" % (APP_NAME_EN, INVITE_PREFIX))
    body = clean[len(INVITE_PREFIX):]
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
