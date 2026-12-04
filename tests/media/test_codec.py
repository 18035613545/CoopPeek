# -*- coding: utf-8 -*-
"""测试 cooppeek.media.codec：H.264 编解码回环、重建回滚、关闭不可复活与错误自愈。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np

from cooppeek.core.constants import CODEC_H264
from cooppeek.media import codec


class CodecTests(unittest.TestCase):
    def test_h264_roundtrip_and_contiguous_output(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, keyint=30, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")
        dec = codec.VideoDecoder(CODEC_H264)
        self.addCleanup(dec.close)
        self.assertTrue(dec.available)

        frame = np.zeros((96, 160, 3), dtype=np.uint8)
        frame[20:60, 30:120] = (40, 180, 220)
        res = enc.encode(frame, raw_ts=123_456, force_key=True)
        self.assertIsNotNone(res)
        assert res is not None
        nal, is_key, ms, out_ts = res
        self.assertTrue(is_key)
        self.assertGreater(len(nal), 20)
        self.assertGreaterEqual(ms, 0.0)
        self.assertEqual(out_ts, 123_456)

        decoded = dec.decode(nal)
        self.assertGreaterEqual(len(decoded), 1)
        self.assertEqual(decoded[0].shape, (96, 160, 3))
        self.assertTrue(decoded[0].flags["C_CONTIGUOUS"])

    def test_close_prevents_resurrection(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="x264")
        enc.close()
        self.assertFalse(enc.available)
        self.assertFalse(enc.set_bitrate(1_200_000))
        self.assertFalse(enc.set_fps(60))
        self.assertFalse(enc.set_size(320, 180))
        self.assertFalse(enc.available)

    def test_set_fps_and_set_size_rollback_on_failure(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")
        with patch.object(enc, "_create_ctx_with", return_value=(None, "")):
            self.assertFalse(enc.set_fps(60))
            self.assertEqual(enc._fps, 30)
            self.assertFalse(enc.set_size(320, 180))
            self.assertEqual((enc._w, enc._h), (160, 96))
            self.assertTrue(enc.available)

    def test_preset_mismatch_falls_back_to_family_default(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset="veryfast")
        opts = enc._build_options("h264_nvenc", 1_000_000)
        self.assertEqual(opts["preset"], codec._NVENC_PRESET)
        enc2 = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset="p5")
        opts2 = enc2._build_options("libx264", 1_000_000)
        self.assertEqual(opts2["preset"], codec._X264_PRESET)

    def test_decoder_corrupt_nal_sets_needs_keyframe(self) -> None:
        dec = codec.VideoDecoder(CODEC_H264)
        self.addCleanup(dec.close)
        if not dec.available:
            self.skipTest("PyAV 解码器不可用")
        fake_ctx = type(
            "_BadCtx",
            (),
            {
                "decode": staticmethod(lambda _pkt: (_ for _ in ()).throw(RuntimeError("bad nal"))),
                "flush_buffers": staticmethod(lambda: None),
            },
        )()
        dec._ctx = fake_ctx
        self.assertEqual(dec.decode(b"\x00\x00\x00\x01\xff"), [])
        self.assertTrue(dec.needs_keyframe)
        dec.clear_needs_keyframe()
        self.assertFalse(dec.needs_keyframe)
