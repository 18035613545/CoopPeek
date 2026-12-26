# -*- coding: utf-8 -*-
"""观看端 Channel 音频解码/切源清空、ViewerController 持久化与 UI 音频控件测试。"""

from __future__ import annotations

import array
import copy
import math
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from cooppeek.core.config import load_config
from cooppeek.core.constants import (
    AUDIO_FRAME_SAMPLES,
    AUDIO_SAMPLE_RATE,
    CODEC_OPUS,
    DEFAULT_CONFIG,
)
from cooppeek.host.runtime import HostRuntime
from cooppeek.media.audio import AudioPlayer, OpusEncoder
from cooppeek.protocol.framing import pack_audio
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.viewer.channel import Channel
from cooppeek.viewer.controller import ViewerController


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def _make_opus_payload() -> bytes:
    enc = OpusEncoder()
    try:
        samples = array.array("h")
        for i in range(AUDIO_FRAME_SAMPLES):
            v = int(10000 * math.sin(2.0 * math.pi * 440.0 * i / AUDIO_SAMPLE_RATE))
            samples.append(v)
            samples.append(v)
        pkts = enc.encode(samples.tobytes())
        assert pkts
        return pkts[0]
    finally:
        enc.close()


class TestChannelAudioPlayback(unittest.TestCase):
    def test_channel_decodes_audio_and_flushes_on_switch_source(self) -> None:
        ch = Channel(
            name="test",
            addr="127.0.0.1:5700",
            auto_start=False,
            active=True,
        )
        ch.set_audio_muted(False)
        ch.set_audio_volume(0.8)
        ch._audio_player.close()
        ch._audio_player = AudioPlayer(
            max_jitter_frames=8,
            prefill_frames=2,
            sink_factory=lambda _r, _c: (None, None),
        )
        self.addCleanup(ch._audio_player.close)

        opus_bytes = _make_opus_payload()
        wire = pack_audio(opus_bytes, ts=1000, codec=CODEC_OPUS, seq=1)
        # 去掉 5 字节帧头得到载荷
        ch._handle_audio_packet(wire[5:])
        self.assertGreaterEqual(ch._audio_player.buffered_frames, 1)

        # 切换画面源必须立即清空音频缓冲，防止旧源残留音频串音
        ch._active_sock = None
        ch.switch_source("peer_2")
        self.assertEqual(ch._audio_player.buffered_frames, 0)

    def test_inactive_channel_ignores_audio_packets(self) -> None:
        ch = Channel(name="bg", addr="127.0.0.1:5700", auto_start=False, active=False)
        ch._audio_player.close()
        ch._audio_player = AudioPlayer(
            max_jitter_frames=8,
            prefill_frames=2,
            sink_factory=lambda _r, _c: (None, None),
        )
        self.addCleanup(ch._audio_player.close)

        wire = pack_audio(_make_opus_payload(), ts=1000, codec=CODEC_OPUS, seq=1)
        ch._handle_audio_packet(wire[5:])
        self.assertEqual(ch._audio_player.buffered_frames, 0)


class TestViewerControllerAudioPersistence(unittest.TestCase):
    def test_mute_and_volume_persist_in_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            with patch("cooppeek.core.config.config_path", return_value=str(cfg_path)):
                cfg: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
                ctrl = ViewerController(cfg, auto_start_channels=False, config_path=str(cfg_path))
                self.assertFalse(ctrl.audio_muted)
                self.assertAlmostEqual(ctrl.audio_volume, 1.0, places=3)

                ctrl.set_audio_muted(True)
                ctrl.set_audio_volume(0.42)
                ctrl._saver.flush()

                reloaded = load_config(str(cfg_path))
                self.assertTrue(reloaded["viewer"]["audio_muted"])
                self.assertAlmostEqual(reloaded["viewer"]["audio_volume"], 0.42, places=2)


class TestAudioUiControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = _ensure_app()

    def test_overlay_mute_button_syncs_and_fires_callback(self) -> None:
        toggled: list[bool] = []
        ov = OverlayWindow(
            on_toggle_mute=lambda: toggled.append(True),
        )
        self.addCleanup(ov.close)
        self.assertIsNotNone(ov._mute_btn)
        assert ov._mute_btn is not None
        self.assertEqual(ov._mute_btn.text(), "静音")
        ov._mute_btn.click()
        self.assertEqual(toggled, [True])

        ov.set_audio_muted(True)
        self.assertTrue(ov.audio_muted())
        self.assertEqual(ov._mute_btn.text(), "已静音")
        self.assertTrue(ov._mute_btn.isChecked())

    def test_viewer_panel_mute_and_volume_controls(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        mutes: list[bool] = []
        vols: list[float] = []
        panel.sig_audio_muted_toggled.connect(mutes.append)
        panel.sig_audio_volume_changed.connect(vols.append)

        panel._chk_mute.setChecked(True)
        self.assertEqual(mutes, [True])

        panel._volume_slider.setValue(35)
        self.assertEqual(panel._volume_val.text(), "35%")
        self.assertEqual(len(vols), 1)
        self.assertAlmostEqual(vols[0], 0.35, places=2)

        # 程序化回填不触发冗余信号
        panel.set_audio_muted_value(False)
        panel.set_audio_volume_value(0.75)
        self.assertEqual(mutes, [True])
        self.assertEqual(len(vols), 1)
        self.assertEqual(panel._volume_val.text(), "75%")

    def test_host_console_audio_toggle_updates_runtime(self) -> None:
        cfg: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["audio"]["enabled"] = False
        rt = HostRuntime(cfg)
        win = HostConsoleWindow(rt, monitors=["0: 全部屏幕", "1: 主显示器"], windows=[])
        self.addCleanup(win.close)
        self.assertFalse(win._audio_en_chk.isChecked())

        with patch.object(win, "_submit_config_save") as mock_save:
            win._audio_en_chk.setChecked(True)
            self.assertTrue(rt.audio_enabled)
            mock_save.assert_called_once()


if __name__ == "__main__":
    unittest.main()
