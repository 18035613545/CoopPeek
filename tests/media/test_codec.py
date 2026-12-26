# -*- coding: utf-8 -*-
"""测试 cooppeek.media.codec：H.264 编解码回环、重建回滚、关闭不可复活与错误自愈。"""

from __future__ import annotations

import threading
import unittest
import weakref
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
        enc = codec.VideoEncoder(
            160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset="veryfast"
        )
        opts = enc._build_options("h264_nvenc", 1_000_000)
        self.assertEqual(opts["preset"], codec._NVENC_PRESET)
        # 废弃的旧版 FFmpeg NVENC 预设应回退至 p5 并记录一次告警
        legacy_nvenc_presets = (
            "llhq",
            "fast",
            "default",
            "lossless",
            "slow",
            "medium",
            "hq",
            "ll",
            "llhp",
            "hp",
            "bd",
        )
        for legacy in legacy_nvenc_presets:
            enc_legacy = codec.VideoEncoder(
                160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset=legacy
            )
            for nvenc_name in ("h264_nvenc", "hevc_nvenc"):
                with patch.object(codec, "_warn_once") as warn_mock:
                    nvenc_opts = enc_legacy._build_options(nvenc_name, 1_000_000)
                self.assertEqual(nvenc_opts["preset"], codec._NVENC_PRESET)
                warn_mock.assert_called_once_with(
                    "preset-mismatch-nvenc-%s" % legacy,
                    "codec.preset=%r 不是 NVENC 预设，已改用默认 %s 以避免退回软件编码",
                    legacy,
                    codec._NVENC_PRESET,
                )
        # 现代 p1~p7 NVENC 预设应原样透传且不告警
        for modern in ("p1", "p2", "p3", "p4", "p5", "p6", "p7"):
            enc_modern = codec.VideoEncoder(
                160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset=modern
            )
            for nvenc_name in ("h264_nvenc", "hevc_nvenc"):
                with patch.object(codec, "_warn_once") as warn_mock:
                    nvenc_opts = enc_modern._build_options(nvenc_name, 1_000_000)
                self.assertEqual(nvenc_opts["preset"], modern)
                warn_mock.assert_not_called()
        enc2 = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset="p5")
        opts2 = enc2._build_options("libx264", 1_000_000)
        self.assertEqual(opts2["preset"], codec._X264_PRESET)
        with patch.object(codec, "_warn_once") as warn_mock:
            opts3 = enc2._build_options("libx265", 1_000_000)
        self.assertEqual(opts3["preset"], codec._X265_PRESET)
        warn_mock.assert_called_once_with(
            "preset-mismatch-sw-p5",
            "codec.preset=%r 不是软件编码预设，已改用默认 %s",
            "p5",
            codec._X265_PRESET,
        )
        # 合法预设与空预设应按家族原样透传或取默认值
        enc_valid = codec.VideoEncoder(
            160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset="fast"
        )
        self.assertEqual(enc_valid._build_options("libx264", 1_000_000)["preset"], "fast")
        self.assertEqual(enc_valid._build_options("libx265", 1_000_000)["preset"], "fast")
        enc_empty = codec.VideoEncoder(
            160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg", preset=""
        )
        self.assertEqual(
            enc_empty._build_options("libx265", 1_000_000)["preset"], codec._X265_PRESET
        )

    def test_reconfigure_rejects_concurrent_calls(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")

        entered = threading.Event()
        release = threading.Event()
        fake_ctx = type("_FakeCtx", (), {"width": 160, "height": 96, "close": lambda self: None})()

        def _slow_create(_names: list[str], _bitrate: int) -> tuple[object, str]:
            entered.set()
            release.wait(timeout=2.0)
            return fake_ctx, "libx264"

        result: list[bool] = []
        with patch.object(enc, "_create_ctx_with", side_effect=_slow_create):
            worker = threading.Thread(target=lambda: result.append(enc.set_fps(60)))
            worker.start()
            self.assertTrue(entered.wait(timeout=2.0))
            # 锁外重建期间，其他并发变更应被 _reconfiguring 拒绝且不破坏尺寸状态
            self.assertFalse(enc.set_fps(45))
            self.assertFalse(enc.set_size(320, 180))
            self.assertFalse(enc.set_bitrate(1_200_000))
            self.assertEqual((enc._w, enc._h), (160, 96))
            release.set()
            worker.join(timeout=2.0)

        self.assertEqual(result, [True])
        self.assertEqual(enc._fps, 60)
        self.assertFalse(enc._reconfiguring)

    def test_mid_rebuild_close_retires_new_context(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")

        class _NoCloseCtx:
            width = 160
            height = 96

        ctx_ref: list[weakref.ref[_NoCloseCtx]] = []

        def _create_then_close(_names: list[str], _bitrate: int) -> tuple[object, str]:
            enc.close()
            new_ctx = _NoCloseCtx()
            ctx_ref.append(weakref.ref(new_ctx))
            return new_ctx, "libx264"

        with patch.object(enc, "_create_ctx_with", side_effect=_create_then_close):
            self.assertFalse(enc.set_bitrate(1_200_000))

        self.assertFalse(enc.available)
        self.assertIsNone(enc._ctx)
        self.assertFalse(enc._reconfiguring)
        self.assertEqual(len(ctx_ref), 1)
        self.assertIsNone(ctx_ref[0]())

    def test_close_clears_ctx_without_close_method(self) -> None:
        self.assertFalse(hasattr(codec.VideoEncoder, "_retire_ctx"))

        class _EncoderCtx:
            width = 160
            height = 96

        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, encoder_sel="jpeg")
        enc_ctx = _EncoderCtx()
        enc._ctx = enc_ctx
        enc.name = "libx264"
        self.assertTrue(enc.available)
        enc.close()
        self.assertIsNone(enc._ctx)
        self.assertFalse(enc.available)
        self.assertEqual(enc.name, "")

        flushed = False

        class _DecoderCtx:
            def flush_buffers(self) -> None:
                nonlocal flushed
                flushed = True

        dec = codec.VideoDecoder(CODEC_H264)
        dec._ctx = _DecoderCtx()
        self.assertTrue(dec.available)
        dec.close()
        self.assertTrue(flushed)
        self.assertIsNone(dec._ctx)
        self.assertFalse(dec.available)

    def test_set_bitrate_hysteresis(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=1_000_000, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")

        fake_ctx = type("_FakeCtx", (), {"width": 160, "height": 96, "close": lambda self: None})()
        with patch.object(
            enc, "_create_ctx_with", return_value=(fake_ctx, "libx264")
        ) as create_spy:
            # 恰好落在 15% 迟滞阈值内（含边界）时不触发重建
            self.assertFalse(enc.set_bitrate(1_150_000))
            self.assertFalse(enc.set_bitrate(850_000))
            self.assertEqual(create_spy.call_count, 0)
            self.assertEqual(enc.bitrate, 1_000_000)

            # 超过 15% 阈值触发重建并更新码率
            self.assertTrue(enc.set_bitrate(1_150_001))
            self.assertEqual(create_spy.call_count, 1)
            self.assertEqual(enc.bitrate, 1_150_001)

            # 自定义较小迟滞阈值可触发重建
            self.assertTrue(enc.set_bitrate(1_220_000, hysteresis=0.05))
            self.assertEqual(create_spy.call_count, 2)
            self.assertEqual(enc.bitrate, 1_220_000)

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

    def test_decode_without_bgr_conversion_and_frame_to_bgr(self) -> None:
        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=600_000, keyint=30, encoder_sel="x264")
        self.addCleanup(enc.close)
        if not enc.available:
            self.skipTest("libx264 不可用")

        nals: list[bytes] = []
        for idx in range(6):
            frame = np.zeros((96, 160, 3), dtype=np.uint8)
            frame[16:80, 10 + idx * 15 : 60 + idx * 15] = (30 + idx * 25, 180, 220 - idx * 20)
            res = enc.encode(frame, raw_ts=1000 + idx * 33_333, force_key=(idx == 0))
            self.assertIsNotNone(res)
            assert res is not None
            nals.append(res[0])

        dec_full = codec.VideoDecoder(CODEC_H264)
        self.addCleanup(dec_full.close)
        self.assertTrue(dec_full.available)
        full_last = None
        for nal in nals:
            frames = dec_full.decode(nal)
            if frames:
                full_last = frames[-1]
        self.assertIsNotNone(full_last)
        assert full_last is not None

        dec_raw = codec.VideoDecoder(CODEC_H264)
        self.addCleanup(dec_raw.close)
        self.assertTrue(dec_raw.available)

        to_ndarray_calls = 0

        class _FrameSpy:
            def __init__(self, inner: object) -> None:
                self._inner = inner

            def to_ndarray(self, *args: object, **kwargs: object) -> object:
                nonlocal to_ndarray_calls
                to_ndarray_calls += 1
                return self._inner.to_ndarray(*args, **kwargs)  # type: ignore[attr-defined]

        real_ctx = dec_raw._ctx

        class _CtxProxy:
            def decode(self, pkt: object) -> list[_FrameSpy]:
                return [_FrameSpy(f) for f in real_ctx.decode(pkt)]

            def flush_buffers(self) -> None:
                real_ctx.flush_buffers()

        dec_raw._ctx = _CtxProxy()
        # convert_to_bgr=False 直接返回原始 AVFrame，不触发 to_ndarray
        last_av = None
        for nal in nals:
            raw_frames = dec_raw.decode(nal, convert_to_bgr=False)
            if raw_frames:
                last_av = raw_frames[-1]
        self.assertIsNotNone(last_av)
        self.assertEqual(to_ndarray_calls, 0)
        self.assertEqual(dec_raw.decoded_frames, dec_full.decoded_frames)

        # 仅对最后一帧调用 frame_to_bgr，返回与逐帧解码一致的 C 连续 BGR 数组
        converted = dec_raw.frame_to_bgr(last_av)
        self.assertIsNotNone(converted)
        assert converted is not None
        self.assertEqual(to_ndarray_calls, 1)
        self.assertTrue(converted.flags["C_CONTIGUOUS"])
        self.assertTrue(np.array_equal(converted, full_last))

    def test_hw_open_failure_cached_and_sw_not_cached(self) -> None:
        probed: list[str] = []
        sw_fail_once = {"libx265": True}

        def _fake_create_ctx(name: str, _bitrate: int) -> object:
            probed.append(name)
            if name in codec._HW_ENCODERS:
                raise RuntimeError("no hardware gpu")
            if name == "libx265" and sw_fail_once["libx265"]:
                sw_fail_once["libx265"] = False
                raise RuntimeError("transient sw error")
            return type("_FakeCtx", (), {"width": 160, "height": 96})()

        with (
            patch.object(codec, "_FAILED_HW_ENCODERS", set()),
            patch.object(codec.av, "Codec", return_value=object()),
            patch.object(codec.VideoEncoder, "_create_ctx", side_effect=_fake_create_ctx),
        ):
            enc = codec.VideoEncoder(160, 96, fps=30, bitrate=1_000_000, encoder_sel="auto")
            self.addCleanup(enc.close)
            self.assertEqual(enc.name, "libx264")
            self.assertEqual(codec._FAILED_HW_ENCODERS, set(codec._HW_ENCODERS))
            self.assertNotIn("libx265", codec._FAILED_HW_ENCODERS)
            self.assertNotIn("libx264", codec._FAILED_HW_ENCODERS)

            # 后续多次动态重建不再重复探测已失败的硬件编码器，且优先复用当前 active 编码器
            self.assertTrue(enc.set_fps(60))
            self.assertTrue(enc.set_size(320, 180))
            self.assertTrue(enc.set_bitrate(2_000_000))
            self.assertTrue(enc._recreate(2_000_000))
            for hw_name in codec._HW_ENCODERS:
                self.assertEqual(probed.count(hw_name), 1)

            # 软件编码器失败不被永久缓存，新实例仍可正常打开 libx265
            enc2 = codec.VideoEncoder(160, 96, fps=30, bitrate=1_000_000, encoder_sel="hevc")
            self.addCleanup(enc2.close)
            self.assertEqual(enc2.name, "libx265")
            for hw_name in codec._HW_ENCODERS:
                self.assertEqual(probed.count(hw_name), 1)

    def test_pick_encoder_prioritizes_active_codec(self) -> None:
        with (
            patch.object(codec, "_FAILED_HW_ENCODERS", set()),
            patch.object(codec.av, "Codec", return_value=object()),
        ):
            enc = codec.VideoEncoder(160, 96, fps=30, bitrate=1_000_000, encoder_sel="jpeg")
            enc._encoder_sel = "auto"
            enc.name = "libx264"
            picked = enc._pick_encoder()
            self.assertEqual(picked[0], "libx264")
            self.assertEqual(
                picked,
                [
                    "libx264",
                    "hevc_nvenc",
                    "hevc_qsv",
                    "hevc_amf",
                    "h264_nvenc",
                    "h264_qsv",
                    "h264_amf",
                    "libx265",
                ],
            )

            # 确认未修改全局 _ENCODER_CHAIN 顺序
            self.assertEqual(
                codec._ENCODER_CHAIN["auto"],
                [
                    "hevc_nvenc",
                    "hevc_qsv",
                    "hevc_amf",
                    "h264_nvenc",
                    "h264_qsv",
                    "h264_amf",
                    "libx265",
                    "libx264",
                ],
            )

    def test_qsv_and_amf_chains_normalization_and_build_options(self) -> None:
        from cooppeek.core.constants import CODEC_HEVC

        # 规范键、旧名映射与 codec_id 映射
        self.assertIn("qsv", codec.CANONICAL_ENCODERS)
        self.assertIn("amf", codec.CANONICAL_ENCODERS)
        for raw, expected in (
            ("qsv", "qsv"),
            ("h264_qsv", "qsv"),
            ("hevc_qsv", "qsv"),
            ("amf", "amf"),
            ("h264_amf", "amf"),
            ("hevc_amf", "amf"),
        ):
            self.assertEqual(codec.normalize_encoder_sel(raw), expected)

        self.assertEqual(codec._ENCODER_CHAIN["qsv"], ["h264_qsv", "libx264"])
        self.assertEqual(codec._ENCODER_CHAIN["amf"], ["h264_amf", "libx264"])
        self.assertEqual(codec._CODEC_BY_NAME["hevc_qsv"], CODEC_HEVC)
        self.assertEqual(codec._CODEC_BY_NAME["hevc_amf"], CODEC_HEVC)
        self.assertEqual(codec._CODEC_BY_NAME["h264_qsv"], CODEC_H264)
        self.assertEqual(codec._CODEC_BY_NAME["h264_amf"], CODEC_H264)

        # QSV 低延迟参数与预设校验
        enc_qsv_ok = codec.VideoEncoder(
            160, 96, fps=30, bitrate=1_000_000, encoder_sel="jpeg", preset="fast"
        )
        for qsv_name in ("h264_qsv", "hevc_qsv"):
            with patch.object(codec, "_warn_once") as warn_mock:
                opts = enc_qsv_ok._build_options(qsv_name, 2_000_000)
            self.assertEqual(opts["preset"], "fast")
            self.assertEqual(opts["async_depth"], "1")
            self.assertEqual(opts["look_ahead"], "0")
            self.assertEqual(opts["bf"], "0")
            self.assertEqual(opts["b"], "2000000")
            warn_mock.assert_not_called()

        enc_qsv_bad = codec.VideoEncoder(
            160, 96, fps=30, bitrate=1_000_000, encoder_sel="jpeg", preset="p5"
        )
        with patch.object(codec, "_warn_once") as warn_mock:
            opts_bad = enc_qsv_bad._build_options("h264_qsv", 2_000_000)
        self.assertEqual(opts_bad["preset"], codec._QSV_PRESET)
        warn_mock.assert_called_once()

        # AMF 低延迟参数与预设校验
        enc_amf_ok = codec.VideoEncoder(
            160, 96, fps=30, bitrate=1_000_000, encoder_sel="jpeg", preset="balanced"
        )
        for amf_name in ("h264_amf", "hevc_amf"):
            with patch.object(codec, "_warn_once") as warn_mock:
                opts = enc_amf_ok._build_options(amf_name, 2_000_000)
            self.assertEqual(opts["usage"], "ultralowlatency")
            self.assertEqual(opts["quality"], "balanced")
            self.assertEqual(opts["rc"], "vbr_latency")
            self.assertEqual(opts["header_insertion_mode"], "idr")
            self.assertEqual(opts["b"], "2000000")
            warn_mock.assert_not_called()

        enc_amf_bad = codec.VideoEncoder(
            160, 96, fps=30, bitrate=1_000_000, encoder_sel="jpeg", preset="p5"
        )
        with patch.object(codec, "_warn_once") as warn_mock:
            opts_bad_amf = enc_amf_bad._build_options("hevc_amf", 2_000_000)
        self.assertEqual(opts_bad_amf["quality"], codec._AMF_PRESET)
        warn_mock.assert_called_once()

        # 无 QSV/AMF 硬件时选择 qsv 或 amf 应安全跳过硬件并回退至 libx264
        def _only_sw(name: str, _mode: str) -> object:
            if name in codec._HW_ENCODERS:
                raise RuntimeError("hw unavailable")
            return object()

        with (
            patch.object(codec, "_FAILED_HW_ENCODERS", set()),
            patch.object(codec.av, "Codec", side_effect=_only_sw),
        ):
            enc_fallback = codec.VideoEncoder(
                160, 96, fps=30, bitrate=1_000_000, encoder_sel="jpeg"
            )
            enc_fallback._encoder_sel = "qsv"
            self.assertEqual(enc_fallback._pick_encoder(), ["libx264"])
            enc_fallback._encoder_sel = "amf"
            self.assertEqual(enc_fallback._pick_encoder(), ["libx264"])

    def test_context_retired_strictly_outside_lock(self) -> None:
        class _TrackingRLock:
            def __init__(self) -> None:
                self._inner = threading.RLock()
                self.depth = 0

            def __enter__(self) -> _TrackingRLock:
                self._inner.acquire()
                self.depth += 1
                return self

            def __exit__(self, *args: object) -> None:
                self.depth -= 1
                self._inner.release()

        del_depths: list[tuple[str, int]] = []
        lock = _TrackingRLock()

        class _TrackedCtx:
            def __init__(self, tag: str, width: int = 160, height: int = 96) -> None:
                self.tag = tag
                self.width = width
                self.height = height

            def __del__(self) -> None:
                del_depths.append((self.tag, lock.depth))

        enc = codec.VideoEncoder(160, 96, fps=30, bitrate=1_000_000, encoder_sel="jpeg")
        enc._lock = lock  # type: ignore[assignment]
        enc._encoder_sel = "x264"
        enc._ctx = _TrackedCtx("init")
        enc.name = "libx264"
        enc._last_bitrate = 1_000_000

        # 验证 _install_ctx 与 _close_ctx 返回被替换的旧上下文
        replaced = enc._install_ctx(_TrackedCtx("manual"), "libx264", 1_000_000)
        self.assertEqual(replaced.tag, "init")
        del replaced

        specs = iter(
            [
                ("after_fps", 160, 96),
                ("after_size", 320, 180),
                ("after_bitrate", 320, 180),
            ]
        )

        def _make_next(_names: list[str], _bps: int) -> tuple[object, str]:
            tag, w, h = next(specs)
            return _TrackedCtx(tag, w, h), "libx264"

        with patch.object(enc, "_create_ctx_with", side_effect=_make_next):
            self.assertTrue(enc.set_fps(60))
            self.assertTrue(enc.set_size(320, 180))
            self.assertTrue(enc.set_bitrate(2_000_000))

        # 模拟重建期间编码器被关闭：新构造的废弃上下文也应在锁外释放
        def _create_then_close(_names: list[str], _bps: int) -> tuple[object, str]:
            enc.close()
            return _TrackedCtx("discarded_new", 320, 180), "libx264"

        with patch.object(enc, "_create_ctx_with", side_effect=_create_then_close):
            self.assertFalse(enc.set_bitrate(3_000_000))

        expected_tags = {
            "init",
            "manual",
            "after_fps",
            "after_size",
            "after_bitrate",
            "discarded_new",
        }
        self.assertEqual({tag for tag, _ in del_depths}, expected_tags)
        for tag, depth in del_depths:
            self.assertEqual(depth, 0, f"上下文 {tag} 在持有 self._lock (depth={depth}) 时被释放")
