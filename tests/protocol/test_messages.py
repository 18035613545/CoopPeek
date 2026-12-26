# -*- coding: utf-8 -*-
"""检查控制消息、房间成员与质量反馈的结构约束。"""

import json
import unittest
from collections.abc import Iterator
from unittest.mock import patch

from cooppeek.core.constants import (
    FB_STUCK_BACKLOG_MS,
    FB_STUCK_DROP_PCT,
    FEEDBACK_FIELDS,
    MAX_CTRL_PAYLOAD,
    MSG_CTRL,
    ROOM_MAX_MEMBERS,
    ROOM_MEMBER_NAME_MAX,
)
from cooppeek.protocol.framing import RecvBuffer, pack_msg, pack_raw_ctrl
from cooppeek.protocol.messages import (
    KICK_CODE_ACCOUNT_REVOKED,
    KICK_CODE_KICKED,
    KICK_REASON_MAX_LEN,
    Act,
    KickNotice,
    QualityFeedback,
    RoomMember,
    RoomState,
    RoomStateBroadcaster,
    auth_result_body,
    build_kick_msg,
    build_room_state,
    feedback_is_decode_bound,
    feedback_is_stuck,
    feedback_to_dict,
    parse_feedback,
    parse_kick_msg,
    parse_room_state,
    proto_compatible,
)


class TestMessages(unittest.TestCase):
    def test_auth_result_preserves_protocol_fields(self) -> None:
        extra = {"action": "ping", "ok": False, "msg": "旧消息", "proto": [2, 6], "room": "小队"}
        self.assertEqual(
            auth_result_body(True, "已登录", extra),
            {
                "action": "auth_result",
                "ok": True,
                "msg": "已登录",
                "proto": [3, 1],
                "room": "小队",
            },
        )
        self.assertEqual(extra["proto"], [2, 6])

    def test_protocol_version_compatibility_and_validation(self) -> None:
        self.assertEqual(proto_compatible({"proto": [3, 1]}), (True, False))
        self.assertEqual(proto_compatible({"proto": [3, 0]}), (True, True))
        for msg in (
            None,
            {},
            *(
                {"proto": proto}
                for proto in (
                    [2, 6],
                    [3],
                    [3, -1],
                    [3, True],
                    [3, 0.0],
                    [3, "0"],
                    (3, 0),
                    [3, 0, 0],
                )
            ),
        ):
            with self.subTest(msg=msg):
                self.assertEqual(proto_compatible(msg), (False, False))

    def test_room_state_round_trip(self) -> None:
        first = RoomMember("one", "队友", "example.test:5700", True, "two", False, False)
        second = RoomMember("two", is_self=True)
        wire = build_room_state(" 晚间小队 ", " one ", iter((first, second)))
        self.assertEqual(wire["action"], Act.ROOM_STATE.value)
        self.assertNotIn("is_self", wire["members"][1])
        self.assertEqual(
            parse_room_state(wire),
            RoomState(
                "晚间小队",
                "one",
                [
                    RoomMember("one", "队友", "example.test:5700", True, "two", False, True),
                    RoomMember("two"),
                ],
            ),
        )

    def test_room_state_skips_invalid_and_duplicate_rows(self) -> None:
        label = "队" * ROOM_MEMBER_NAME_MAX
        wire = {
            "action": "room_state",
            "room_name": " " + label + "尾",
            "self_id": " b ",
            "members": [
                None,
                {},
                {"id": 1},
                {"id": "a", "name": None, "sharing": 1, "watching": " ", "stale": "true"},
                {"id": " a ", "name": "重名"},
                {"id": "b", "is_self": False, "stale": True},
            ],
        }
        self.assertEqual(
            parse_room_state(wire),
            RoomState(
                label,
                "b",
                [
                    RoomMember("a"),
                    RoomMember("b", stale=True, is_self=True),
                ],
            ),
        )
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

    def test_room_state_broadcaster_matches_pack_msg_byte_for_byte(self) -> None:
        members = [
            RoomMember("one", '队友 "A" \\ \n\t', "example.test:5700", True, "two", False, False),
            RoomMember("two", "游离代理\ud800文本\udfff", "127.0.0.1:5701", False, " ", True, True),
            RoomMember(
                " " + "x" * (ROOM_MEMBER_NAME_MAX + 10) + " ", "n" * (ROOM_MEMBER_NAME_MAX + 5)
            ),
        ]
        room_names = [
            " 晚间小队 ",
            '  "Room" \\ \n\t\x00  ',
            "代理房名\ud800测试\udfff",
            "房" * (ROOM_MEMBER_NAME_MAX + 8),
        ]
        self_ids = [
            " one ",
            "two",
            '  "id"\\x\n\t\x01  ',
            "\ud800peer\udfff",
            "",
            "s" * (ROOM_MEMBER_NAME_MAX + 12),
        ]
        for room_name in room_names:
            broadcaster = RoomStateBroadcaster(room_name, members)
            for self_id in self_ids:
                with self.subTest(room_name=room_name, self_id=self_id):
                    actual = broadcaster.pack_for(self_id)
                    expected = pack_msg(build_room_state(room_name, self_id, members))
                    self.assertEqual(actual, expected)

                    buf = RecvBuffer()
                    buf.extend(actual)
                    item = buf.pop()
                    assert item is not None
                    kind, payload, _raw = item
                    self.assertEqual(kind, MSG_CTRL)
                    self.assertEqual(len(buf), 0)
                    decoded = json.loads(bytes(payload).decode("utf-8"))
                    expected_decoded = json.loads(expected[5:].decode("utf-8"))
                    self.assertEqual(parse_room_state(decoded), parse_room_state(expected_decoded))

    def test_room_state_broadcaster_member_limit_and_payload_limit(self) -> None:
        def members() -> Iterator[RoomMember]:
            for idx in range(ROOM_MAX_MEMBERS):
                yield RoomMember(str(idx))
            self.fail("广播器不应继续消费超限的迭代器")

        broadcaster = RoomStateBroadcaster("小队", members())
        # 1024 个成员超过默认 64 KiB MAX_CTRL_PAYLOAD，必须被 _pack 拦截
        with self.assertRaises(ValueError):
            broadcaster.pack_for("0")
        with patch("cooppeek.protocol.framing.MAX_CTRL_PAYLOAD", 256 * 1024):
            actual = broadcaster.pack_for("0")
            expected = pack_msg(
                build_room_state("小队", "0", (RoomMember(str(i)) for i in range(ROOM_MAX_MEMBERS)))
            )
            self.assertEqual(actual, expected)

        with self.assertRaises(ValueError):
            pack_raw_ctrl(b"")
        with self.assertRaises(ValueError):
            pack_raw_ctrl(b"x" * (MAX_CTRL_PAYLOAD + 1))
        with patch("cooppeek.protocol.framing.MAX_CTRL_PAYLOAD", 64):
            small_broadcaster = RoomStateBroadcaster("小队", [RoomMember("viewer:1", "alice")])
            with self.assertRaises(ValueError):
                small_broadcaster.pack_for("viewer:1")

    def test_feedback_filters_invalid_fields_and_clamps_numeric_values(self) -> None:
        for name, (lo, hi) in FEEDBACK_FIELDS.items():
            for value, expected in ((-1, lo), (10**400, hi), (1.25, 1.25)):
                with self.subTest(name=name, value=value):
                    feedback = parse_feedback({name: value, "extra": 1})
                    assert feedback is not None
                    self.assertEqual(feedback_to_dict(feedback), {name: expected})
        self.assertIsNone(
            parse_feedback(
                {
                    "fps": True,
                    "src_fps": "30",
                    "lat_ms": float("nan"),
                    "rtt_ms": float("inf"),
                    "decode_ms": float("-inf"),
                }
            )
        )
        self.assertIsNone(parse_feedback([]))
        self.assertEqual(feedback_to_dict(QualityFeedback(fps=0.0)), {"fps": 0.0})

    def test_feedback_thresholds_and_source_fps_precedence(self) -> None:
        self.assertFalse(feedback_is_stuck(None))
        self.assertFalse(
            feedback_is_stuck(
                QualityFeedback(backlog_ms=FB_STUCK_BACKLOG_MS - 1, drop_pct=FB_STUCK_DROP_PCT - 1)
            )
        )
        self.assertTrue(feedback_is_stuck(QualityFeedback(backlog_ms=FB_STUCK_BACKLOG_MS)))
        self.assertTrue(feedback_is_stuck(QualityFeedback(drop_pct=FB_STUCK_DROP_PCT)))
        feedback = QualityFeedback(fps=20.0, src_fps=40.0, decode_ms=20.0)
        self.assertFalse(feedback_is_decode_bound(None))
        self.assertTrue(feedback_is_decode_bound(feedback))
        self.assertTrue(feedback_is_decode_bound(feedback, fps=float("nan")))
        self.assertFalse(feedback_is_decode_bound(feedback, fps=20.0))

    def test_kick_message_build_parse_and_sanitization(self) -> None:
        self.assertEqual(Act.KICK.value, "kick")
        default_kick = build_kick_msg()
        self.assertEqual(default_kick["action"], "kick")
        self.assertEqual(default_kick["code"], KICK_CODE_KICKED)
        self.assertTrue(default_kick["reason"])
        self.assertEqual(
            parse_kick_msg(default_kick),
            KickNotice(code=KICK_CODE_KICKED, reason=default_kick["reason"]),
        )

        revoked = build_kick_msg(code=KICK_CODE_ACCOUNT_REVOKED)
        parsed_revoked = parse_kick_msg(revoked)
        self.assertIsNotNone(parsed_revoked)
        assert parsed_revoked is not None
        self.assertEqual(parsed_revoked.code, KICK_CODE_ACCOUNT_REVOKED)
        self.assertIn("账号", parsed_revoked.reason)

        dirty_reason = "第一行\r\n第二行\x07" + ("甲" * (KICK_REASON_MAX_LEN + 50))
        parsed_dirty = parse_kick_msg(
            {"action": "kick", "code": "kicked\n\x00", "reason": dirty_reason}
        )
        self.assertIsNotNone(parsed_dirty)
        assert parsed_dirty is not None
        self.assertEqual(parsed_dirty.code, "kicked")
        self.assertLessEqual(len(parsed_dirty.reason), KICK_REASON_MAX_LEN)
        self.assertNotIn("\n", parsed_dirty.reason)
        self.assertNotIn("\r", parsed_dirty.reason)
        self.assertNotIn("\x07", parsed_dirty.reason)
        self.assertTrue(parsed_dirty.reason.endswith("…"))

        self.assertIsNone(parse_kick_msg(None))
        self.assertIsNone(parse_kick_msg({"action": "ping"}))
