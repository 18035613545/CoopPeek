# -*- coding: utf-8 -*-
"""统一控制动作与结构化数据，避免两端对同一字段作出不同解释。"""

import json
import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from enum import Enum
from itertools import islice
from typing import Any

from cooppeek.core.constants import (
    FB_DECODE_BOUND_RATIO,
    FB_STUCK_BACKLOG_MS,
    FB_STUCK_DROP_PCT,
    FEEDBACK_FIELDS,
    PROTOCOL_VERSION,
    ROOM_MAX_MEMBERS,
    ROOM_MEMBER_NAME_MAX,
)
from cooppeek.protocol.framing import pack_raw_ctrl


class Act(str, Enum):
    PROBE = "probe"
    CHAL = "chal"
    AUTH_PROOF = "auth_proof"
    REG_PROOF = "reg_proof"
    AUTH_RESULT = "auth_result"
    PING = "ping"
    PONG = "pong"
    ROOM_STATE = "room_state"
    WATCH = "watch"
    WATCH_REJECT = "watch_reject"
    UNSHARE = "unshare"
    REQ_KEYFRAME = "req_keyframe"
    CAP_PROBE = "cap_probe"
    CAP = "cap"
    FEEDBACK = "feedback"
    FB_ADJUST = "fb_adjust"
    SHARE_REQUEST = "share_request"
    SHARE_INVITE = "share_invite"
    SHARE_DEMAND = "share_demand"
    KICK = "kick"


KICK_CODE_KICKED = "kicked"
KICK_CODE_ACCOUNT_REVOKED = "account_revoked"
KICK_CODE_MAX_LEN = 64
KICK_REASON_MAX_LEN = 200
_DEFAULT_KICK_REASONS: dict[str, str] = {
    KICK_CODE_KICKED: "你已被房主移出房间",
    KICK_CODE_ACCOUNT_REVOKED: "你的账号已被房主移除",
}


@dataclass(frozen=True)
class KickNotice:
    code: str = KICK_CODE_KICKED
    reason: str = _DEFAULT_KICK_REASONS[KICK_CODE_KICKED]


def _sanitize_single_line(raw: Any, max_len: int, default: str = "") -> str:
    if not isinstance(raw, str):
        return default
    text = raw.replace("\r", " ").replace("\n", " ")
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if not text:
        return default
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def build_kick_msg(code: str = KICK_CODE_KICKED, reason: str = "") -> dict[str, Any]:
    clean_code = _sanitize_single_line(code, KICK_CODE_MAX_LEN, default=KICK_CODE_KICKED)
    default_reason = _DEFAULT_KICK_REASONS.get(clean_code, _DEFAULT_KICK_REASONS[KICK_CODE_KICKED])
    clean_reason = _sanitize_single_line(reason, KICK_REASON_MAX_LEN, default=default_reason)
    return {
        "action": Act.KICK.value,
        "code": clean_code,
        "reason": clean_reason,
    }


def parse_kick_msg(msg: Any) -> KickNotice | None:
    if not isinstance(msg, dict) or msg.get("action") != Act.KICK:
        return None
    clean_code = _sanitize_single_line(msg.get("code"), KICK_CODE_MAX_LEN, default=KICK_CODE_KICKED)
    default_reason = _DEFAULT_KICK_REASONS.get(clean_code, _DEFAULT_KICK_REASONS[KICK_CODE_KICKED])
    clean_reason = _sanitize_single_line(
        msg.get("reason"), KICK_REASON_MAX_LEN, default=default_reason
    )
    return KickNotice(code=clean_code, reason=clean_reason)


def auth_result_body(ok: bool, msg: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        **(extra or {}),
        "action": Act.AUTH_RESULT.value,
        "ok": ok,
        "msg": msg,
        "proto": list(PROTOCOL_VERSION),
    }


def proto_compatible(msg: Any) -> tuple[bool, bool]:
    """返回（主版本兼容，次版本不一致）；缺少或畸形版本不视为兼容。"""
    proto = msg.get("proto") if isinstance(msg, dict) else None
    if not isinstance(proto, list) or len(proto) != 2:
        return False, False
    major, minor = proto
    if (
        type(major) is not int
        or type(minor) is not int
        or major != PROTOCOL_VERSION[0]
        or minor < 0
    ):
        return False, False
    return True, minor != PROTOCOL_VERSION[1]


@dataclass(frozen=True)
class RoomMember:
    id: str
    name: str = ""
    addr: str = ""
    sharing: bool = False
    watching: str = "local"
    stale: bool = False
    is_self: bool = False


@dataclass(frozen=True)
class RoomState:
    room_name: str
    self_id: str
    members: list[RoomMember]


def _clip(text: Any) -> str:
    return text.strip()[:ROOM_MEMBER_NAME_MAX] if isinstance(text, str) else ""


def _encode_utf8_safe(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "replace")


def _build_member_rows(members: Iterable[RoomMember]) -> list[dict[str, Any]]:
    rows = []
    for member in islice(members, ROOM_MAX_MEMBERS):
        rows.append(
            {
                "id": _clip(member.id),
                "name": _clip(member.name),
                "addr": _clip(member.addr),
                "sharing": member.sharing is True,
                "watching": _clip(member.watching) or "local",
                "stale": member.stale is True,
            }
        )
    return rows


def build_room_state(room_name: str, self_id: str, members: Iterable[RoomMember]) -> dict[str, Any]:
    rows = _build_member_rows(members)
    # 成员表可在广播中共享；是否为自己只取收件人的 self_id，不信成员行的声明。
    return {
        "action": Act.ROOM_STATE.value,
        "room_name": _clip(room_name),
        "self_id": _clip(self_id),
        "members": rows,
    }


class RoomStateBroadcaster:
    """单次广播内预序列化共享房间名与成员表，按收件人仅拼接 self_id 与控制帧头。"""

    __slots__ = ("_prefix", "_suffix")

    def __init__(self, room_name: str, members: Iterable[RoomMember]) -> None:
        rows = _build_member_rows(members)
        prefix_text = (
            f'{{"action": {json.dumps(Act.ROOM_STATE.value, ensure_ascii=False)}, '
            f'"room_name": {json.dumps(_clip(room_name), ensure_ascii=False)}, '
            f'"self_id": '
        )
        suffix_text = f', "members": {json.dumps(rows, ensure_ascii=False)}}}'
        self._prefix = _encode_utf8_safe(prefix_text)
        self._suffix = _encode_utf8_safe(suffix_text)

    def pack_for(self, self_id: str) -> bytes:
        self_id_bytes = _encode_utf8_safe(json.dumps(_clip(self_id), ensure_ascii=False))
        return pack_raw_ctrl(b"".join((self._prefix, self_id_bytes, self._suffix)))


def parse_room_state(msg: Any) -> RoomState | None:
    if not isinstance(msg, dict) or msg.get("action") != Act.ROOM_STATE:
        return None
    rows = msg.get("members")
    if not isinstance(rows, list):
        return None
    members = []
    seen: set[str] = set()
    self_id = _clip(msg.get("self_id"))
    for row in islice(rows, ROOM_MAX_MEMBERS):
        if not isinstance(row, dict):
            continue
        mid = _clip(row.get("id"))
        if not mid or mid in seen:
            continue
        seen.add(mid)
        members.append(
            RoomMember(
                mid,
                _clip(row.get("name")),
                _clip(row.get("addr")),
                row.get("sharing") is True,
                _clip(row.get("watching")) or "local",
                row.get("stale") is True,
                mid == self_id,
            )
        )
    return RoomState(_clip(msg.get("room_name")), self_id, members)


@dataclass(frozen=True)
class QualityFeedback:
    fps: float | None = None
    src_fps: float | None = None
    lat_ms: float | None = None
    rtt_ms: float | None = None
    backlog_ms: float | None = None
    drop_pct: float | None = None
    decode_ms: float | None = None


def parse_feedback(msg: Any) -> QualityFeedback | None:
    if not isinstance(msg, dict):
        return None
    values: dict[str, float] = {}
    for name, (lo, hi) in FEEDBACK_FIELDS.items():
        val = msg.get(name)
        if type(val) is int or (type(val) is float and math.isfinite(val)):
            # 先夹紧再转 float，极大的 JSON 整数也不会溢出。
            values[name] = float(max(lo, min(hi, val)))
    return QualityFeedback(**values) if values else None


def feedback_to_dict(fb: QualityFeedback) -> dict[str, float]:
    return {key: val for key, val in asdict(fb).items() if val is not None}


def feedback_is_stuck(fb: QualityFeedback | None) -> bool:
    return fb is not None and (
        (fb.backlog_ms or 0) >= FB_STUCK_BACKLOG_MS or (fb.drop_pct or 0) >= FB_STUCK_DROP_PCT
    )


def feedback_is_decode_bound(fb: QualityFeedback | None, fps: float | None = None) -> bool:
    if fb is None:
        return False
    # 源帧率优先；用较低的显示帧率作预算会错把解码瓶颈当作网络瓶颈。
    rate = fps if fps is not None and math.isfinite(fps) and fps > 0 else fb.src_fps or fb.fps
    return bool(rate and (fb.decode_ms or 0) * rate >= 1000.0 * FB_DECODE_BOUND_RATIO)
