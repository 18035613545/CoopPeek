# -*- coding: utf-8 -*-
"""CP03 MSG_AUDIO (0x04) 二进制封包、解包、头预览与 RecvBuffer 单元测试。"""

from __future__ import annotations

import struct
import unittest

from cooppeek.core.constants import (
    CODEC_OPUS,
    MAX_AUDIO_PAYLOAD,
    MSG_AUDIO,
    PROTOCOL_VERSION,
)
from cooppeek.protocol.framing import (
    RecvBuffer,
    pack_audio,
    parse_audio,
    peek_audio_header,
)
from cooppeek.protocol.messages import proto_compatible


class TestAudioFraming(unittest.TestCase):
    def test_pack_parse_and_peek_audio_roundtrip(self) -> None:
        raw_opus = b"\xf8\xff\xfe" + bytes(range(64))
        wire = pack_audio(raw_opus, ts=123456789, codec=CODEC_OPUS, flags=0x03, seq=42)

        buf = RecvBuffer()
        buf.extend(wire[:7])
        self.assertIsNone(buf.pop())
        buf.extend(wire[7:])

        msg = buf.pop()
        self.assertIsNotNone(msg)
        assert msg is not None
        kind, payload, raw = msg
        self.assertEqual(kind, MSG_AUDIO)
        self.assertIsNone(raw)

        ts_us, codec, flags, seq = peek_audio_header(payload)
        self.assertEqual(ts_us, 123456789)
        self.assertEqual(codec, CODEC_OPUS)
        self.assertEqual(flags, 0x03)
        self.assertEqual(seq, 42)

        pkt = parse_audio(payload)
        self.assertEqual(pkt.ts, 123456789)
        self.assertEqual(pkt.codec, CODEC_OPUS)
        self.assertEqual(pkt.flags, 0x03)
        self.assertEqual(pkt.seq, 42)
        self.assertEqual(pkt.data, raw_opus)

    def test_recv_buffer_raw_passthrough_for_audio(self) -> None:
        wire = pack_audio(b"opus-frame", ts=999, codec=CODEC_OPUS, flags=0, seq=7)
        buf = RecvBuffer()
        buf.extend(wire)
        msg = buf.pop(raw_kinds=frozenset({MSG_AUDIO}))
        self.assertIsNotNone(msg)
        assert msg is not None
        kind, _payload, raw = msg
        self.assertEqual(kind, MSG_AUDIO)
        self.assertEqual(raw, wire)

    def test_parse_and_peek_reject_short_or_bad_codec_payload(self) -> None:
        with self.assertRaises(ValueError):
            parse_audio(b"\x00" * 10)
        with self.assertRaises(ValueError):
            peek_audio_header(b"\x00" * 13)
        with self.assertRaises(ValueError):
            pack_audio(b"abc", ts=1, codec=99)

    def test_recv_buffer_rejects_oversized_audio_payload(self) -> None:
        oversized_hdr = struct.pack(">BI", MSG_AUDIO, MAX_AUDIO_PAYLOAD + 1)
        buf = RecvBuffer()
        buf.extend(oversized_hdr)
        with self.assertRaises(ValueError):
            buf.pop()

    def test_protocol_version_3_1_backward_compatible_with_3_0(self) -> None:
        self.assertEqual(PROTOCOL_VERSION, (3, 1))
        self.assertEqual(proto_compatible({"proto": [3, 1]}), (True, False))
        self.assertEqual(proto_compatible({"proto": [3, 0]}), (True, True))
        self.assertEqual(proto_compatible({"proto": [2, 9]}), (False, False))


if __name__ == "__main__":
    unittest.main()
