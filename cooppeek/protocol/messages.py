# -*- coding: utf-8 -*-
"""统一控制动作与结构化数据，避免两端对同一字段作出不同解释。"""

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
    SHARE_INVITE_REPLY = "share_invite_reply"
    SHARE_DEMAND = "share_demand"


def auth_result_body(ok: bool, msg: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    return {**(extra or {}), "action": Act.AUTH_RESULT.value, "ok": ok,
            "msg": msg, "proto": list(PROTOCOL_VERSION)}


def proto_compatible(msg: Any) -> tuple[bool, bool]:
    """返回（主版本兼容，次版本不一致）；缺少或畸形版本不视为兼容。"""
    proto = msg.get("proto") if isinstance(msg, dict) else None
    if not isinstance(proto, list) or len(proto) != 2:
        return False, False
    major, minor = proto
    if type(major) is not int or type(minor) is not int or major != PROTOCOL_VERSION[0] or minor < 0:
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


def build_room_state(room_name: str, self_id: str, members: Iterable[RoomMember]) -> dict[str, Any]:
    rows = []
    for member in islice(members, ROOM_MAX_MEMBERS):
        rows.append({"id": _clip(member.id), "name": _clip(member.name), "addr": _clip(member.addr),
                     "sharing": member.sharing is True, "watching": _clip(member.watching) or "local",
                     "stale": member.stale is True})
    # 成员表可在广播中共享；是否为自己只取收件人的 self_id，不信成员行的声明。
    return {"action": Act.ROOM_STATE.value, "room_name": _clip(room_name),
            "self_id": _clip(self_id), "members": rows}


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
        members.append(RoomMember(mid, _clip(row.get("name")), _clip(row.get("addr")),
                                  row.get("sharing") is True, _clip(row.get("watching")) or "local",
                                  row.get("stale") is True, mid == self_id))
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
    return fb is not None and ((fb.backlog_ms or 0) >= FB_STUCK_BACKLOG_MS
                               or (fb.drop_pct or 0) >= FB_STUCK_DROP_PCT)


def feedback_is_decode_bound(fb: QualityFeedback | None, fps: float | None = None) -> bool:
    if fb is None:
        return False
    # 源帧率优先；用较低的显示帧率作预算会错把解码瓶颈当作网络瓶颈。
    rate = fps if fps is not None and math.isfinite(fps) and fps > 0 else fb.src_fps or fb.fps
    return bool(rate and (fb.decode_ms or 0) * rate >= 1000.0 * FB_DECODE_BOUND_RATIO)
