# -*- coding: utf-8 -*-
"""检查控制消息、房间成员与质量反馈的结构约束。"""

import unittest
from collections.abc import Iterator

from cooppeek.core.constants import (
    FB_STUCK_BACKLOG_MS,
    FB_STUCK_DROP_PCT,
    FEEDBACK_FIELDS,
    ROOM_MAX_MEMBERS,
    ROOM_MEMBER_NAME_MAX,
)
from cooppeek.protocol.messages import (
    Act,
    QualityFeedback,
    RoomMember,
    RoomState,
    auth_result_body,
    build_room_state,
    feedback_is_decode_bound,
    feedback_is_stuck,
    feedback_to_dict,
    parse_feedback,
    parse_room_state,
    proto_compatible,
)


class TestMessages(unittest.TestCase):
    def test_auth_result_preserves_protocol_fields(self) -> None:
        extra = {"action": "ping", "ok": False, "msg": "旧消息", "proto": [2, 6], "room": "小队"}
        self.assertEqual(auth_result_body(True, "已登录", extra), {
            "action": "auth_result", "ok": True, "msg": "已登录", "proto": [3, 0], "room": "小队",
        })
        self.assertEqual(extra["proto"], [2, 6])

    def test_protocol_version_compatibility_and_validation(self) -> None:
        self.assertEqual(proto_compatible({"proto": [3, 0]}), (True, False))
        self.assertEqual(proto_compatible({"proto": [3, 1]}), (True, True))
        for msg in (None, {}, *({"proto": proto} for proto in (
            [2, 6], [3], [3, -1], [3, True], [3, 0.0], [3, "0"], (3, 0), [3, 0, 0],
        ))):
            with self.subTest(msg=msg):
                self.assertEqual(proto_compatible(msg), (False, False))

    def test_room_state_round_trip(self) -> None:
        first = RoomMember("one", "队友", "example.test:5700", True, "two", False, False)
        second = RoomMember("two", is_self=True)
        wire = build_room_state(" 晚间小队 ", " one ", iter((first, second)))
        self.assertEqual(wire["action"], Act.ROOM_STATE.value)
        self.assertNotIn("is_self", wire["members"][1])
        self.assertEqual(parse_room_state(wire), RoomState("晚间小队", "one", [
            RoomMember("one", "队友", "example.test:5700", True, "two", False, True),
            RoomMember("two"),
        ]))

    def test_room_state_skips_invalid_and_duplicate_rows(self) -> None:
        label = "队" * ROOM_MEMBER_NAME_MAX
        wire = {"action": "room_state", "room_name": " " + label + "尾", "self_id": " b ", "members": [
            None, {}, {"id": 1}, {"id": "a", "name": None, "sharing": 1, "watching": " ", "stale": "true"},
            {"id": " a ", "name": "重名"}, {"id": "b", "is_self": False, "stale": True},
        ]}
        self.assertEqual(parse_room_state(wire), RoomState(label, "b", [
            RoomMember("a"), RoomMember("b", stale=True, is_self=True),
        ]))
        self.assertIsNone(parse_room_state({"action": "room_state", "members": {}}))
        self.assertIsNone(parse_room_state({"action": "ping", "members": []}))

    def test_room_state_member_limit_on_both_paths(self) -> None:
        def members() -> Iterator[RoomMember]:
            for idx in range(ROOM_MAX_MEMBERS):
                yield RoomMember(str(idx))
            self.fail("构建成员表不应继续消费超限的迭代器")

        wire = build_room_state("小队", "0", members())
        self.assertEqual(len(wire["members"]), ROOM_MAX_MEMBERS)
        wire["members"].append({"id": "overflow"})
        state = parse_room_state(wire)
        assert state is not None
        self.assertEqual(len(state.members), ROOM_MAX_MEMBERS)
        self.assertEqual(state.members[-1].id, str(ROOM_MAX_MEMBERS - 1))

    def test_feedback_filters_invalid_fields_and_clamps_numeric_values(self) -> None:
        for name, (lo, hi) in FEEDBACK_FIELDS.items():
            for value, expected in ((-1, lo), (10**400, hi), (1.25, 1.25)):
                with self.subTest(name=name, value=value):
                    feedback = parse_feedback({name: value, "extra": 1})
                    assert feedback is not None
                    self.assertEqual(feedback_to_dict(feedback), {name: expected})
        self.assertIsNone(parse_feedback({"fps": True, "src_fps": "30", "lat_ms": float("nan"),
                                          "rtt_ms": float("inf"), "decode_ms": float("-inf")}))
        self.assertIsNone(parse_feedback([]))
        self.assertEqual(feedback_to_dict(QualityFeedback(fps=0.0)), {"fps": 0.0})

    def test_feedback_thresholds_and_source_fps_precedence(self) -> None:
        self.assertFalse(feedback_is_stuck(None))
        self.assertFalse(feedback_is_stuck(QualityFeedback(backlog_ms=FB_STUCK_BACKLOG_MS - 1,
                                                          drop_pct=FB_STUCK_DROP_PCT - 1)))
        self.assertTrue(feedback_is_stuck(QualityFeedback(backlog_ms=FB_STUCK_BACKLOG_MS)))
        self.assertTrue(feedback_is_stuck(QualityFeedback(drop_pct=FB_STUCK_DROP_PCT)))
        feedback = QualityFeedback(fps=20.0, src_fps=40.0, decode_ms=20.0)
        self.assertFalse(feedback_is_decode_bound(None))
        self.assertTrue(feedback_is_decode_bound(feedback))
        self.assertTrue(feedback_is_decode_bound(feedback, fps=float("nan")))
        self.assertFalse(feedback_is_decode_bound(feedback, fps=20.0))
