# -*- coding: utf-8 -*-
"""测试 cooppeek.media.pipeline：负缓存退避、编码异常护栏、采集自愈与参数解析。"""

from __future__ import annotations

import ast
import inspect
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np

from cooppeek.media import codec, pipeline


class PipelineTests(unittest.TestCase):
    def test_all_encoder_encode_calls_inside_try(self) -> None:
        """AST 结构断言：pipeline.py 内每处 .encode() 调用都必须位于 try 块中。"""
        tree = ast.parse(inspect.getsource(pipeline))
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        encode_calls: list[ast.Call] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "encode"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "_encoder"
            ):
                encode_calls.append(node)
        self.assertGreaterEqual(len(encode_calls), 2)
        for call_node in encode_calls:
            cur: ast.AST | None = call_node
            inside_try = False
            while cur is not None:
                if isinstance(cur, ast.Try):
                    inside_try = True
                    break
                cur = parents.get(cur)
            self.assertTrue(inside_try, "发现未包裹在 try 内的 _encoder.encode 调用")

    def test_frame_encoder_build_backoff_and_jpeg_fallback(self) -> None:
        fe = pipeline.FrameEncoder(
            fps=30,
            bitrate=1_000_000,
            keyint=60,
            encoder_sel="auto",
            target_width=320,
        )
        img = np.full((180, 320, 3), 80, dtype=np.uint8)
        with patch.object(codec, "VideoEncoder", side_effect=RuntimeError("no gpu")) as ctor:
            f1 = fe.encode(img, 1000)
            self.assertIsNotNone(f1)
            assert f1 is not None
            self.assertFalse(f1.is_video)
            self.assertEqual(fe.backoff, 2.0)
            # 退避期内不再重建 VideoEncoder
            f2 = fe.encode(img, 2000)
            self.assertIsNotNone(f2)
            self.assertEqual(ctor.call_count, 1)

    def test_fps_backoff_isolated_from_build_backoff(self) -> None:
        fake_enc = MagicMock()
        fake_enc.available = True
        fake_enc.set_fps.return_value = False
        fake_enc.set_size.return_value = True
        fake_enc.set_bitrate.return_value = False
        fake_enc.encode.return_value = (b"\x00\x00\x00\x01\x65", True, 1.0, 1000)
        fake_enc.codec_id = 1
        fake_enc.bitrate = 1_000_000
        fake_enc.keyframe_sent = 1

        fe = pipeline.FrameEncoder(fps=30, bitrate=1_000_000, keyint=60, encoder_sel="auto")
        img = np.zeros((160, 160, 3), dtype=np.uint8)
        with patch.object(codec, "VideoEncoder", return_value=fake_enc):
            ef1 = fe.encode(img, 1000, fps=30)
            self.assertIsNotNone(ef1)
            ef2 = fe.encode(img, 2000, fps=15)
            self.assertIsNotNone(ef2)
            self.assertEqual(fe.fps_backoff, 2.0)
            self.assertEqual(fe.backoff, 1.0)
            # 退避期内不再每帧重试 set_fps
            fe.encode(img, 3000, fps=15)
            self.assertEqual(fake_enc.set_fps.call_count, 1)

    def test_bitrate_backoff_isolated_hysteresis_and_reset(self) -> None:
        fake_enc = MagicMock()
        fake_enc.available = True
        fake_enc.set_fps.return_value = True
        fake_enc.set_size.return_value = True
        fake_enc.set_bitrate.return_value = False
        fake_enc.encode.return_value = (b"\x00\x00\x00\x01\x65", True, 1.0, 1000)
        fake_enc.codec_id = 1
        fake_enc.bitrate = 1_000_000
        fake_enc.keyframe_sent = 1

        fe = pipeline.FrameEncoder(fps=30, bitrate=1_000_000, keyint=60, encoder_sel="auto")
        img = np.zeros((160, 160, 3), dtype=np.uint8)
        clock = [100.0]

        with (
            patch.object(codec, "VideoEncoder", return_value=fake_enc),
            patch.object(pipeline.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            # 稳态码率与 15% 迟滞带内变化不触发 set_bitrate，也不增加 bitrate_backoff
            self.assertIsNotNone(fe.encode(img, 1000, bitrate=1_000_000))
            self.assertIsNotNone(fe.encode(img, 2000, bitrate=1_150_000))
            self.assertIsNotNone(fe.encode(img, 3000, bitrate=850_000))
            self.assertEqual(fake_enc.set_bitrate.call_count, 0)
            self.assertEqual(fe.bitrate_backoff, 1.0)

            # 30 帧连续码率更新失败：仅触发 1 次 set_bitrate，退避升至 2.0 且不影响其他退避状态
            for i in range(30):
                clock[0] += 0.03
                self.assertIsNotNone(fe.encode(img, 4000 + i * 33_333, bitrate=2_000_000))
            self.assertEqual(fake_enc.set_bitrate.call_count, 1)
            self.assertEqual(fe.bitrate_backoff, 2.0)
            self.assertEqual(fe.backoff, 1.0)
            self.assertEqual(fe.fps_backoff, 1.0)

            # 验证指数退避上限 30s（2 -> 4 -> 8 -> 16 -> 30 -> 30）
            for expected in (4.0, 8.0, 16.0, 30.0, 30.0):
                clock[0] += 31.0
                fe.encode(img, 50_000, bitrate=2_000_000)
                self.assertEqual(fe.bitrate_backoff, expected)

            # set_bitrate 成功后立即重置退避为 1.0
            fake_enc.set_bitrate.return_value = True
            clock[0] += 31.0
            fe.encode(img, 60_000, bitrate=2_000_000)
            self.assertEqual(fe.bitrate_backoff, 1.0)

    def test_bitrate_backoff_resets_on_encoder_instance_change(self) -> None:
        def _make_enc() -> MagicMock:
            enc = MagicMock()
            enc.available = True
            enc.set_fps.return_value = True
            enc.set_size.return_value = True
            enc.set_bitrate.return_value = False
            enc.encode.return_value = (b"\x00\x00\x00\x01\x65", True, 1.0, 1000)
            enc.codec_id = 1
            enc.bitrate = 1_000_000
            enc.keyframe_sent = 1
            return enc

        enc1 = _make_enc()
        enc2 = _make_enc()
        fe = pipeline.FrameEncoder(fps=30, bitrate=1_000_000, keyint=60, encoder_sel="auto")
        img = np.zeros((160, 160, 3), dtype=np.uint8)
        clock = [100.0]

        with (
            patch.object(codec, "VideoEncoder", side_effect=[enc1, enc2]),
            patch.object(pipeline.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            fe.encode(img, 1000, bitrate=1_000_000)
            fe.encode(img, 2000, bitrate=2_000_000)
            self.assertEqual(fe.bitrate_backoff, 2.0)

            # 编码器失效重建产生新 enc_id，应重置 bitrate_backoff
            enc1.available = False
            fe.encode(img, 3000, bitrate=1_000_000)
            self.assertIs(fe.encoder, enc2)
            self.assertEqual(fe.bitrate_backoff, 1.0)

    def test_capture_source_owned_false_never_rebuilds(self) -> None:
        fake_cap = MagicMock()
        fake_cap.working = True
        fake_cap.consecutive_errors = 0
        fake_cap.grab.side_effect = RuntimeError("fail")
        src = pipeline.CaptureSource(
            capture=fake_cap,
            owned=False,
            rebuild_on_errors=2,
            sleep_on_error=0.0,
        )
        with patch.object(pipeline, "CaptureManager") as cm:
            self.assertIsNone(src.grab())
            self.assertIsNone(src.grab())
            cm.assert_not_called()
        src.close()
        fake_cap.close.assert_called_once()

    def test_still_gate_edge_callback_and_pipeline_params(self) -> None:
        edges: list[bool] = []
        gate = pipeline.StillGate(point_thr=10, ratio_thr=0.005, quiet_s=0.0, on_edge=edges.append)
        img = np.zeros((32, 32, 3), dtype=np.uint8)
        self.assertTrue(gate.check(img))
        self.assertFalse(gate.check(img))
        self.assertFalse(gate.check(img))
        self.assertEqual(edges, [True])

        cfg: dict[str, Any] = {
            "host": {
                "fps": "bad",
                "codec": {"min_bitrate_kbps": 5000, "max_bitrate_kbps": 1000},
            }
        }
        params = pipeline.PipelineParams.from_config(cfg)
        self.assertEqual(params.base_fps, 30)
        self.assertEqual(params.min_bitrate, 1_000_000)
        self.assertEqual(params.max_bitrate, 5_000_000)

    def test_pipeline_params_still_frames_upper_bound_and_normalization(self) -> None:
        cfg: dict[str, Any] = {
            "host": {
                "fps": 999,
                "jpeg_quality": 150,
                "codec": {
                    "encoder": "libx264",
                    "target_width": 1280,
                    "min_bitrate_kbps": 32,
                    "max_bitrate_kbps": 8000,
                    "keyint": 9999,
                    "preset": "fast",
                },
                "perf": {
                    "still": {
                        "enabled": True,
                        "probe_fps": 5,
                        "still_frames": 9999,
                        "point_thr": 300,
                        "ratio_thr": 2.5,
                    }
                },
            }
        }
        params = pipeline.PipelineParams.from_config(cfg)
        self.assertEqual(params.base_fps, 240)
        self.assertEqual(params.base_quality, 100)
        self.assertEqual(params.encoder_sel, "x264")
        self.assertEqual(params.target_width, 1280)
        self.assertEqual(params.min_bitrate, 64_000)
        self.assertEqual(params.max_bitrate, 8_000_000)
        self.assertEqual(params.keyint, 3600)
        self.assertEqual(params.codec_preset, "fast")
        self.assertTrue(params.still_enabled)
        self.assertAlmostEqual(params.still_probe_interval, 0.2)
        # still_frames 上限为 3600，按 probe_fps=5 折算为 720.0 秒
        self.assertAlmostEqual(params.still_quiet_s, 3600 * 0.2)
        self.assertEqual(params.point_thr, 255)
        self.assertAlmostEqual(params.ratio_thr, 1.0)

        # 未配置 target_width 时应默认 1280（720p）
        default_params = pipeline.PipelineParams.from_config({})
        self.assertEqual(default_params.target_width, 1280)

    def test_frame_encoder_live_target_width_and_encoder_hotswap(self) -> None:
        def _make_enc(name: str) -> MagicMock:
            enc = MagicMock()
            enc.name = name
            enc.available = True
            enc.set_fps.return_value = True
            enc.set_size.return_value = True
            enc.set_bitrate.return_value = True
            enc.encode.return_value = (b"\x00\x00\x00\x01\x65", True, 1.0, 1000)
            enc.codec_id = 1
            enc.bitrate = 1_000_000
            enc.keyframe_sent = 1
            return enc

        enc1 = _make_enc("libx264")
        enc2 = _make_enc("hevc_qsv")
        dropped: list[int] = []
        built: list[str] = []

        fe = pipeline.FrameEncoder(
            fps=30,
            bitrate=1_000_000,
            keyint=60,
            encoder_sel="x264",
            target_width=854,
            on_build=lambda enc, _w, _h, _b: built.append(enc.name),
            on_drop=lambda: dropped.append(1),
        )
        img = np.zeros((1080, 1920, 3), dtype=np.uint8)

        with patch.object(codec, "VideoEncoder", side_effect=[enc1, enc2]) as ctor:
            # 1. 初始按 target_width=854 编码
            f1 = fe.encode(img, 1000)
            self.assertIsNotNone(f1)
            assert f1 is not None
            self.assertEqual((f1.w, f1.h), (854, 480))
            self.assertEqual(built, ["libx264"])

            # 2. 在线调整 target_width 至 1280，应触发 set_size 并输出 1280x720
            f2 = fe.encode(img, 2000, target_width=1280)
            self.assertIsNotNone(f2)
            assert f2 is not None
            self.assertEqual((f2.w, f2.h), (1280, 720))
            enc1.set_size.assert_called_once_with(1280, 720)

            # 3. 在线切换编码器至 qsv：销毁旧编码器、触发 on_drop、重建并强制关键帧
            fe._backoff = 16.0
            fe._retry_at = 999_999.0
            f3 = fe.encode(img, 3000, target_width=1280, encoder_sel="h264_qsv")
            self.assertIsNotNone(f3)
            assert f3 is not None
            self.assertTrue(f3.is_video)
            enc1.close.assert_called_once()
            self.assertEqual(len(dropped), 1)
            self.assertIs(fe.encoder, enc2)
            self.assertEqual(fe.encoder_sel, "qsv")
            self.assertEqual(fe.backoff, 1.0)
            self.assertEqual(ctor.call_count, 2)
            self.assertEqual(ctor.call_args_list[1].args[5], "qsv")
            self.assertTrue(enc2.encode.call_args.kwargs["force_key"])

            # 4. 在线切换至 jpeg：关闭并清空视频编码器，返回 JPEG 帧且不再重建 VideoEncoder
            f4 = fe.encode(img, 4000, encoder_sel="jpeg")
            self.assertIsNotNone(f4)
            assert f4 is not None
            self.assertFalse(f4.is_video)
            enc2.close.assert_called_once()
            self.assertIsNone(fe.encoder)
            self.assertEqual(len(dropped), 2)
            self.assertEqual(ctor.call_count, 2)

    def test_capture_source_set_params_passes_window_hwnd_directly(self) -> None:
        fake_cap = MagicMock()
        fake_cap.working = True
        fake_cap.consecutive_errors = 0
        src = pipeline.CaptureSource(
            capture=fake_cap,
            owned=False,
            sleep_on_error=0.0,
        )

        self.assertTrue(src.set_params("mss", 1, None, window_hwnd=None))
        self.assertTrue(src.set_params("mss", 1, (0, 0, 640, 360), window_hwnd=0))
        self.assertTrue(src.set_params("dxgi", 2, None, window_hwnd=12345))

        self.assertEqual(fake_cap.set_params.call_count, 3)
        self.assertEqual(
            fake_cap.set_params.call_args_list[0].args,
            ("mss", 1, None),
        )
        self.assertEqual(
            fake_cap.set_params.call_args_list[0].kwargs,
            {"window_hwnd": None},
        )
        self.assertEqual(
            fake_cap.set_params.call_args_list[1].args,
            ("mss", 1, (0, 0, 640, 360)),
        )
        self.assertEqual(
            fake_cap.set_params.call_args_list[1].kwargs,
            {"window_hwnd": None},
        )
        self.assertEqual(
            fake_cap.set_params.call_args_list[2].args,
            ("dxgi", 2, None),
        )
        self.assertEqual(
            fake_cap.set_params.call_args_list[2].kwargs,
            {"window_hwnd": 12345},
        )

    def test_capture_source_set_params_typeerror_does_not_retry_three_args(self) -> None:
        fake_cap = MagicMock()
        fake_cap.working = True
        fake_cap.consecutive_errors = 0
        fake_cap.set_params.side_effect = TypeError("unexpected keyword argument")
        src = pipeline.CaptureSource(
            capture=fake_cap,
            owned=False,
            sleep_on_error=0.0,
        )

        mock_logger = MagicMock()
        with patch.object(pipeline, "get_logger", return_value=mock_logger):
            ok = src.set_params("mss", 1, None, window_hwnd=None)

        self.assertFalse(ok)
        # 遇到 TypeError 时直接进入外层失败路径，不再回退重试三参数调用
        fake_cap.set_params.assert_called_once_with("mss", 1, None, window_hwnd=None)
        self.assertEqual(src._errors, 1)
        mock_logger.warning.assert_called_once()
