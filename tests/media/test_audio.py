# -*- coding: utf-8 -*-
"""Opus 编解码、PCM 音量缩放、AudioPlayer 抖动缓冲与 WASAPI 软降级单元测试。"""

from __future__ import annotations

import array
import math
import unittest
from unittest.mock import patch

from cooppeek.core.constants import (
    AUDIO_BITRATE_BPS,
    AUDIO_CHANNELS,
    AUDIO_FRAME_SAMPLES,
    AUDIO_SAMPLE_RATE,
    MSG_AUDIO,
)
from cooppeek.media.audio import (
    PCM_FRAME_BYTES,
    AudioCapturePipeline,
    AudioPlayer,
    OpusDecoder,
    OpusEncoder,
    WasapiLoopbackCapture,
    scale_pcm_s16,
)
from cooppeek.protocol.framing import RecvBuffer, parse_audio


def _sine_pcm_frame(freq_hz: float = 440.0, amplitude: int = 12000, phase: int = 0) -> bytes:
    samples = array.array("h")
    for i in range(AUDIO_FRAME_SAMPLES):
        val = int(amplitude * math.sin(2.0 * math.pi * freq_hz * (phase + i) / AUDIO_SAMPLE_RATE))
        samples.append(val)
        samples.append(val)
    return samples.tobytes()


class _FakeCaptureSource:
    def __init__(self, frames: list[bytes], *, available: bool = True) -> None:
        self._frames = list(frames)
        self._available = available
        self.closed = False

    @property
    def available(self) -> bool:
        return self._available

    def read_pcm(self, timeout_s: float = 0.02) -> bytes | None:
        if not self._frames:
            return None
        return self._frames.pop(0)

    def close(self) -> None:
        self.closed = True


class _FakeSink:
    def __init__(self) -> None:
        self.volume = 1.0
        self.reset_count = 0
        self.stopped = False
        self.written: list[bytes] = []

    def setVolume(self, v: float) -> None:
        self.volume = v

    def reset(self) -> None:
        self.reset_count += 1

    def start(self) -> _FakeIoDev:
        return _FakeIoDev(self.written)

    def stop(self) -> None:
        self.stopped = True


class _FakeIoDev:
    def __init__(self, sink_buf: list[bytes]) -> None:
        self._buf = sink_buf

    def write(self, data: bytes) -> int:
        self._buf.append(data)
        return len(data)


class TestOpusCodec(unittest.TestCase):
    def test_opus_encode_decode_roundtrip_and_bitrate(self) -> None:
        enc = OpusEncoder(
            sample_rate=AUDIO_SAMPLE_RATE,
            channels=AUDIO_CHANNELS,
            bitrate=AUDIO_BITRATE_BPS,
        )
        dec = OpusDecoder(sample_rate=AUDIO_SAMPLE_RATE, channels=AUDIO_CHANNELS)
        self.addCleanup(enc.close)
        self.addCleanup(dec.close)

        total_bytes = 0
        decoded_chunks: list[bytes] = []
        num_frames = 25  # 500 ms
        for idx in range(num_frames):
            pcm = _sine_pcm_frame(440.0, 12000, phase=idx * AUDIO_FRAME_SAMPLES)
            self.assertEqual(len(pcm), PCM_FRAME_BYTES)
            packets = enc.encode(pcm)
            for pkt in packets:
                total_bytes += len(pkt)
                out = dec.decode(pkt)
                if out:
                    decoded_chunks.append(out)

        # 500 ms 音频在 64 kbps 下应远低于 100 kbps 门槛
        duration_s = num_frames * 0.02
        bitrate_kbps = (total_bytes * 8.0) / (duration_s * 1000.0)
        self.assertGreater(total_bytes, 0)
        self.assertLess(bitrate_kbps, 100.0)

        all_pcm = b"".join(decoded_chunks)
        self.assertGreater(len(all_pcm), 0)
        vals = array.array("h")
        vals.frombytes(all_pcm)
        peak = max(abs(v) for v in vals)
        self.assertGreater(peak, 500)

        # reset 后应可继续正常解码新帧
        dec.reset()
        fresh_pkts = enc.encode(_sine_pcm_frame(880.0, 10000))
        self.assertTrue(fresh_pkts)
        after_reset = dec.decode(fresh_pkts[0])
        self.assertGreater(len(after_reset), 0)


class TestScalePcm(unittest.TestCase):
    def test_scale_pcm_s16_mute_unity_and_half(self) -> None:
        pcm = array.array("h", [10000, -10000, 20000, -20000]).tobytes()
        self.assertEqual(scale_pcm_s16(pcm, 0.0, False), b"\x00" * len(pcm))
        self.assertEqual(scale_pcm_s16(pcm, 1.0, True), b"\x00" * len(pcm))
        self.assertEqual(scale_pcm_s16(pcm, 1.0, False), pcm)
        half = array.array("h")
        half.frombytes(scale_pcm_s16(pcm, 0.5, False))
        self.assertEqual(list(half), [5000, -5000, 10000, -10000])


class TestAudioPlayer(unittest.TestCase):
    def test_jitter_buffer_bounded_when_no_sink(self) -> None:
        player = AudioPlayer(
            max_jitter_frames=4,
            prefill_frames=2,
            sink_factory=lambda _r, _c: (None, None),
        )
        self.addCleanup(player.close)
        frame = _sine_pcm_frame()

        for _ in range(7):
            player.push_pcm(frame)
        self.assertEqual(player.buffered_frames, 4)
        self.assertEqual(player.dropped_frames, 3)

        player.flush()
        self.assertEqual(player.buffered_frames, 0)

    def test_sink_playback_mute_volume_and_flush(self) -> None:
        fake_sink = _FakeSink()
        player = AudioPlayer(
            max_jitter_frames=6,
            prefill_frames=2,
            sink_factory=lambda _r, _c: (fake_sink, fake_sink.start()),
        )
        self.addCleanup(player.close)
        frame = _sine_pcm_frame()

        # 预缓冲 2 帧后开始冲刷到 sink
        player.push_pcm(frame)
        self.assertEqual(player.buffered_frames, 1)
        self.assertEqual(player.played_frames, 0)

        player.push_pcm(frame)
        self.assertEqual(player.buffered_frames, 0)
        self.assertEqual(player.played_frames, 2)
        self.assertEqual(len(fake_sink.written), 2)

        # 静音后写入的 PCM 必须全部为 0，且 sink volume 为 0
        player.set_muted(True)
        self.assertTrue(player.muted)
        self.assertAlmostEqual(fake_sink.volume, 0.0)
        player.push_pcm(frame)
        self.assertEqual(fake_sink.written[-1], b"\x00" * len(frame))

        # 恢复并调音量 0.5
        player.set_muted(False)
        player.set_volume(0.5)
        self.assertAlmostEqual(player.volume, 0.5)
        self.assertAlmostEqual(fake_sink.volume, 0.5)

        # flush 触发底层 sink.reset()
        player.flush()
        self.assertEqual(fake_sink.reset_count, 1)

    def test_graceful_fallback_when_audio_device_missing(self) -> None:
        # 无声卡/离屏环境中默认构造函数应软降级不抛异常
        player = AudioPlayer(max_jitter_frames=4, prefill_frames=1)
        self.addCleanup(player.close)
        player.push_pcm(_sine_pcm_frame())
        player.flush()


class TestWasapiAndPipeline(unittest.TestCase):
    def test_wasapi_loopback_soft_fallback_when_unavailable(self) -> None:
        with patch("cooppeek.media.audio.sys.platform", "linux"):
            cap = WasapiLoopbackCapture()
            self.assertFalse(cap.available)
            self.assertIsNone(cap.read_pcm(0.01))
            cap.close()

    def test_audio_capture_pipeline_encodes_frames_and_handles_unavailable_device(self) -> None:
        # 设备不可用时 poll_packets 返回空列表且不抛异常
        bad_src = _FakeCaptureSource([], available=False)
        pipe_bad = AudioCapturePipeline(capture_factory=lambda: bad_src)
        self.assertFalse(pipe_bad.available)
        self.assertEqual(pipe_bad.poll_packets(), [])
        pipe_bad.close()
        self.assertTrue(bad_src.closed)

        # 正常采集多帧并封包为带递增序号的 MSG_AUDIO
        frames = [_sine_pcm_frame(440.0, 10000, phase=i * AUDIO_FRAME_SAMPLES) for i in range(4)]
        good_src = _FakeCaptureSource(frames, available=True)
        pipe_ok = AudioCapturePipeline(capture_factory=lambda: good_src)
        self.assertTrue(pipe_ok.available)
        seqs: list[int] = []
        buf = RecvBuffer()
        for _ in range(4):
            for wire in pipe_ok.poll_packets():
                buf.extend(wire)
                msg = buf.pop()
                self.assertIsNotNone(msg)
                assert msg is not None
                kind, payload, _raw = msg
                self.assertEqual(kind, MSG_AUDIO)
                seqs.append(parse_audio(payload).seq)
        pipe_ok.close()
        self.assertTrue(good_src.closed)
        self.assertGreaterEqual(len(seqs), 3)
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))


if __name__ == "__main__":
    unittest.main()
