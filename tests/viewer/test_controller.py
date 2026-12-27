# -*- coding: utf-8 -*-
"""ViewerController 频道去重、布局预设、防重叠定位与去抖落盘测试。"""

import copy
import os
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

from cooppeek.core.config import load_config
from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.protocol.framing import recv_msg
from cooppeek.protocol.messages import Act
from cooppeek.viewer.controller import (
    ALPHA_MAX,
    ALPHA_MIN,
    ViewerController,
    compute_panel_geometry,
    fit_display_width,
)


class TestViewerController(unittest.TestCase):
    def _make_controller(self) -> tuple[ViewerController, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": "主房", "addr": "127.0.0.1:5700"}]
        ctrl = ViewerController(cfg, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl.shutdown)
        return ctrl, cfg_path

    def test_fit_display_width_and_compute_panel_geometry(self) -> None:
        self.assertEqual(fit_display_width(800, 1200, margin=24), 776)
        self.assertEqual(fit_display_width(1920, 1200), 960)
        x, y, w, h = compute_panel_geometry(
            (0, 0, 1366, 728),
            overlay_rect=(20, 20, 480, 270),
            panel_size=(960, 620),
        )
        self.assertGreaterEqual(w, 320)
        self.assertLessEqual(w, 1366)
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)
        self.assertLessEqual(x + w, 1366)
        self.assertLessEqual(y + h, 728)

    def test_add_dedup_switch_and_remove_channel(self) -> None:
        ctrl, cfg_path = self._make_controller()
        with self.assertRaises(ValueError):
            ctrl.add_channel("重复", "127.0.0.1:5700", auto_start=False)

        idx = ctrl.add_channel("二号房", "192.168.1.20:5700", auto_start=False)
        self.assertEqual(idx, 1)
        self.assertEqual(ctrl.active_idx, 1)
        self.assertIsNotNone(ctrl.active_channel)
        assert ctrl.active_channel is not None
        self.assertEqual(ctrl.active_channel.name, "二号房")

        ctrl.step_channel(1)
        self.assertEqual(ctrl.active_idx, 0)
        removed = ctrl.remove_channel(1)
        self.assertIsNotNone(removed)
        self.assertEqual(len(ctrl.channels), 1)
        saved = load_config(cfg_path)
        self.assertEqual(len(saved["viewer"]["channels"]), 1)

    def test_layout_presets_and_debounced_flush_on_shutdown(self) -> None:
        ctrl, cfg_path = self._make_controller()
        res = ctrl.apply_layout_preset("minimap", screen_w=1920)
        self.assertIsNotNone(res)
        assert res is not None
        w, a = res
        self.assertEqual(ctrl.display_width, w)
        self.assertEqual(ctrl.alpha, a)

        self.assertEqual(ctrl.set_alpha(9.9), ALPHA_MAX)
        self.assertEqual(ctrl.set_alpha(0.01), ALPHA_MIN)
        ctrl.set_click_through(False)
        ctrl.set_panel_topmost(False)

        ctrl.shutdown()
        disk = load_config(cfg_path)
        self.assertEqual(disk["viewer"]["display_width"], w)
        self.assertAlmostEqual(disk["viewer"]["alpha"], ALPHA_MIN, places=2)
        self.assertFalse(disk["viewer"]["click_through"])
        self.assertFalse(disk["viewer"]["panel_topmost"])

    def test_post_ui_and_drain(self) -> None:
        ctrl, _ = self._make_controller()
        wakes = 0

        def _wake() -> None:
            nonlocal wakes
            wakes += 1

        ctrl.on_ui_wake = _wake
        ran: list[int] = []
        ctrl.post_ui(lambda: ran.append(42))
        self.assertEqual(wakes, 1)
        self.assertEqual(ctrl.drain_ui_queue(), 1)
        self.assertEqual(ran, [42])

    def test_active_channel_gating_on_init_switch_add_remove(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [
            {"name": "一号房", "addr": "127.0.0.1:5700"},
            {"name": "二号房", "addr": "127.0.0.1:5701"},
            {"name": "三号房", "addr": "127.0.0.1:5702"},
        ]
        ctrl = ViewerController(cfg, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl.shutdown)

        # 初始化时仅 active_channel(0) 激活
        self.assertEqual([ch.is_active for ch in ctrl.channels], [True, False, False])

        # addr_override 存在时仅临时频道 0 激活
        ctrl_ov = ViewerController(
            copy.deepcopy(cfg),
            addr_override="127.0.0.1:5799",
            auto_start_channels=False,
            config_path=cfg_path,
        )
        self.addCleanup(ctrl_ov.shutdown)
        self.assertEqual([ch.is_active for ch in ctrl_ov.channels], [True, False, False, False])

        # 为三个频道挂载 socketpair，验证 switch/add/remove 时 reset 与 REQ_KEYFRAME
        peers: list[socket.socket] = []
        for ch in ctrl.channels:
            c_sock, s_sock = socket.socketpair()
            self.addCleanup(c_sock.close)
            self.addCleanup(s_sock.close)
            s_sock.settimeout(1.0)
            ch._active_sock = c_sock
            peers.append(s_sock)

        ch0, ch1, ch2 = ctrl.channels
        with (
            patch.object(ch0._decoder, "reset", wraps=ch0._decoder.reset) as r0,
            patch.object(ch1._decoder, "reset", wraps=ch1._decoder.reset) as r1,
            patch.object(ch2._decoder, "reset", wraps=ch2._decoder.reset) as r2,
        ):
            # 1) switch_channel(1): ch0 停用下发 WATCH("none")，ch1 激活并 reset + WATCH("local") + REQ_KEYFRAME
            ctrl.switch_channel(1)
            self.assertEqual([ch.is_active for ch in ctrl.channels], [False, True, False])
            self.assertEqual(r0.call_count, 0)
            self.assertEqual(r1.call_count, 1)
            self.assertEqual(r2.call_count, 0)
            self.assertEqual(
                recv_msg(peers[0], deadline=time.monotonic() + 1.0),
                {"action": Act.WATCH.value, "source": "none"},
            )
            self.assertEqual(
                recv_msg(peers[1], deadline=time.monotonic() + 1.0),
                {"action": Act.WATCH.value, "source": "local"},
            )
            msg1 = recv_msg(peers[1], deadline=time.monotonic() + 1.0)
            self.assertEqual(msg1.get("action"), Act.REQ_KEYFRAME)

            # 2) add_channel: 新频道激活，旧激活频道 ch1 停用并下发 WATCH("none")
            idx = ctrl.add_channel("四号房", "127.0.0.1:5703", auto_start=False)
            self.assertEqual(idx, 3)
            self.assertEqual([ch.is_active for ch in ctrl.channels], [False, False, False, True])
            self.assertEqual(
                recv_msg(peers[1], deadline=time.monotonic() + 1.0),
                {"action": Act.WATCH.value, "source": "none"},
            )

            # 3) remove_channel(3) 删除当前激活频道：active_idx 回退到 2，ch2 激活并 reset + WATCH("local") + REQ_KEYFRAME
            ctrl.remove_channel(3)
            self.assertEqual(ctrl.active_idx, 2)
            self.assertEqual([ch.is_active for ch in ctrl.channels], [False, False, True])
            self.assertEqual(r2.call_count, 1)
            self.assertEqual(
                recv_msg(peers[2], deadline=time.monotonic() + 1.0),
                {"action": Act.WATCH.value, "source": "local"},
            )
            msg2 = recv_msg(peers[2], deadline=time.monotonic() + 1.0)
            self.assertEqual(msg2.get("action"), Act.REQ_KEYFRAME)

    def test_detach_and_finalize_removed_channel_split(self) -> None:
        ctrl, cfg_path = self._make_controller()
        ctrl.add_channel("二号房", "192.168.1.20:5700", auto_start=False)
        target = ctrl.channels[1]

        with (
            patch.object(target, "stop", wraps=target.stop) as mock_stop,
            patch.object(ctrl, "save_channels", wraps=ctrl.save_channels) as mock_save,
        ):
            removed = ctrl.detach_channel(1)
            self.assertIs(removed, target)
            self.assertEqual(len(ctrl.channels), 1)
            self.assertEqual(mock_stop.call_count, 0)
            self.assertEqual(mock_save.call_count, 0)

            assert removed is not None
            ctrl.finalize_removed_channel(removed)
            self.assertEqual(mock_stop.call_count, 1)
            self.assertEqual(mock_save.call_count, 1)

        saved = load_config(cfg_path)
        self.assertEqual(len(saved["viewer"]["channels"]), 1)

    def test_fresh_default_config_starts_with_zero_channels(self) -> None:
        self.assertEqual(DEFAULT_CONFIG["viewer"]["server_addr"], "")
        self.assertFalse(DEFAULT_CONFIG["viewer"]["wizard_done"])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")
        cfg = load_config(cfg_path)
        ctrl = ViewerController(cfg, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl.shutdown)

        self.assertEqual(ctrl.channels, [])
        self.assertIsNone(ctrl.active_channel)

    def test_legacy_server_addr_migration_and_wizard_done_gating(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")

        # 1) 旧版 v2 配置（无 channels、wizard_done=False、自定义 server_addr）应迁移一次
        legacy_cfg = copy.deepcopy(DEFAULT_CONFIG)
        legacy_cfg["viewer"]["channels"] = []
        legacy_cfg["viewer"]["server_addr"] = "10.0.0.5:5700"
        legacy_cfg["viewer"]["wizard_done"] = False
        ctrl = ViewerController(legacy_cfg, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl.shutdown)
        self.assertEqual(len(ctrl.channels), 1)
        self.assertEqual(ctrl.channels[0].name, "默认频道")
        self.assertEqual(ctrl.channels[0].addr, "10.0.0.5:5700")

        # 2) 移除唯一频道后写盘清空 server_addr，重启不会复活旧地址
        removed = ctrl.remove_channel(0)
        self.assertIsNotNone(removed)
        self.assertEqual(ctrl.channels, [])
        self.assertIsNone(ctrl.active_channel)
        disk_after_remove = load_config(cfg_path)
        self.assertEqual(disk_after_remove["viewer"]["channels"], [])
        self.assertEqual(disk_after_remove["viewer"]["server_addr"], "")

        ctrl_restarted = ViewerController(
            disk_after_remove, auto_start_channels=False, config_path=cfg_path
        )
        self.addCleanup(ctrl_restarted.shutdown)
        self.assertEqual(ctrl_restarted.channels, [])
        self.assertIsNone(ctrl_restarted.active_channel)

        # 3) wizard_done=True 时即便残留 server_addr 也不得回退生成默认频道
        done_cfg = copy.deepcopy(DEFAULT_CONFIG)
        done_cfg["viewer"]["channels"] = []
        done_cfg["viewer"]["server_addr"] = "10.0.0.5:5700"
        done_cfg["viewer"]["wizard_done"] = True
        ctrl_done = ViewerController(done_cfg, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl_done.shutdown)
        self.assertEqual(ctrl_done.channels, [])
        self.assertIsNone(ctrl_done.active_channel)

        # 4) 首次添加频道会标记 wizard_done=True 并清空 server_addr
        ctrl_restarted.add_channel("开黑房", "10.0.0.8:5700", auto_start=False)
        disk_after_add = load_config(cfg_path)
        self.assertTrue(disk_after_add["viewer"]["wizard_done"])
        self.assertEqual(disk_after_add["viewer"]["server_addr"], "")
        self.assertEqual(len(disk_after_add["viewer"]["channels"]), 1)
        self.assertEqual(disk_after_add["viewer"]["channels"][0]["addr"], "10.0.0.8:5700")

    def test_addr_override_startup_on_empty_config(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "config.json")
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        ctrl = ViewerController(
            cfg,
            addr_override="127.0.0.1:5799",
            auto_start_channels=False,
            config_path=cfg_path,
        )
        self.addCleanup(ctrl.shutdown)

        self.assertEqual(len(ctrl.channels), 1)
        self.assertIsNotNone(ctrl.active_channel)
        assert ctrl.active_channel is not None
        self.assertEqual(ctrl.active_channel.addr, "127.0.0.1:5799")
        self.assertTrue(ctrl.active_channel.ephemeral)
        self.assertTrue(ctrl.active_channel.is_active)

    def test_overlay_pos_visible_and_hotkey_bindings_persistence_and_validation(self) -> None:
        ctrl, cfg_path = self._make_controller()
        self.assertIsNone(ctrl.overlay_pos)
        self.assertTrue(ctrl.overlay_visible)
        self.assertEqual(ctrl.hotkey_bindings, {})

        self.assertEqual(ctrl.set_overlay_pos((320, 180)), (320, 180))
        self.assertFalse(ctrl.set_overlay_visible(False))
        self.assertEqual(
            ctrl.set_hotkey_binding("toggle_overlay", "ctrl + shift + h"), "Ctrl+Shift+H"
        )

        # Duplicate binding against another action must be rejected and keep previous binding
        with self.assertRaises(ValueError):
            ctrl.set_hotkey_binding("toggle_panel", "Ctrl+Shift+H")
        self.assertEqual(ctrl.effective_hotkey_bindings()["toggle_panel"], "Ctrl+Alt+P")

        # Invalid hotkey string must be rejected
        with self.assertRaises(ValueError):
            ctrl.set_hotkey_binding("toggle_panel", "NotAKey")

        ctrl.shutdown()
        disk = load_config(cfg_path)
        self.assertEqual(disk["viewer"]["overlay_pos"], [320, 180])
        self.assertFalse(disk["viewer"]["overlay_visible"])
        self.assertEqual(disk["viewer"]["hotkeys"]["bindings"], {"toggle_overlay": "Ctrl+Shift+H"})

        # Reload into a new ViewerController
        ctrl2 = ViewerController(disk, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl2.shutdown)
        self.assertEqual(ctrl2.overlay_pos, (320, 180))
        self.assertFalse(ctrl2.overlay_visible)
        self.assertEqual(ctrl2.effective_hotkey_bindings()["toggle_overlay"], "Ctrl+Shift+H")

        # Resetting overlay_pos and hotkeys clears persisted overrides
        ctrl2.set_overlay_pos(None)
        ctrl2.reset_hotkey_bindings()
        ctrl2.shutdown()
        disk2 = load_config(cfg_path)
        self.assertIsNone(disk2["viewer"]["overlay_pos"])
        self.assertEqual(disk2["viewer"]["hotkeys"]["bindings"], {})

    def test_malformed_overlay_pos_and_hotkey_bindings_sanitized_on_load(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["overlay_pos"] = [True, 100]
        cfg["viewer"]["hotkeys"]["bindings"] = {
            "toggle_overlay": "BadKey",
            "unknown_action": "Ctrl+Alt+Z",
            "toggle_panel": "ctrl+shift+p",
        }
        ctrl = ViewerController(cfg, auto_start_channels=False)
        self.addCleanup(ctrl.shutdown)
        self.assertIsNone(ctrl.overlay_pos)
        self.assertEqual(ctrl.hotkey_bindings, {"toggle_panel": "Ctrl+Shift+P"})

    def test_hotkey_empty_string_unbinding_persists_and_resets(self) -> None:
        ctrl, cfg_path = self._make_controller()
        self.assertEqual(ctrl.effective_hotkey_bindings()["toggle_share"], "Ctrl+Alt+S")

        # 显式空字符串清除绑定并落盘
        self.assertEqual(ctrl.set_hotkey_binding("toggle_share", ""), "")
        self.assertEqual(ctrl.hotkey_bindings["toggle_share"], "")
        self.assertEqual(ctrl.effective_hotkey_bindings()["toggle_share"], "")

        # 其他动作可复用已清除动作的默认组合键
        self.assertEqual(ctrl.set_hotkey_binding("toggle_panel", "Ctrl+Alt+S"), "Ctrl+Alt+S")
        ctrl.shutdown()

        disk = load_config(cfg_path)
        self.assertEqual(
            disk["viewer"]["hotkeys"]["bindings"],
            {"toggle_share": "", "toggle_panel": "Ctrl+Alt+S"},
        )

        # 重载配置后空绑定必须保留，不得回退默认
        ctrl2 = ViewerController(disk, auto_start_channels=False, config_path=cfg_path)
        self.addCleanup(ctrl2.shutdown)
        self.assertEqual(ctrl2.hotkey_bindings["toggle_share"], "")
        self.assertEqual(ctrl2.effective_hotkey_bindings()["toggle_share"], "")
        self.assertEqual(ctrl2.effective_hotkey_bindings()["toggle_panel"], "Ctrl+Alt+S")

        # 重置热键应恢复所有默认项（含 toggle_share）
        reset_map = ctrl2.reset_hotkey_bindings()
        self.assertEqual(reset_map["toggle_share"], "Ctrl+Alt+S")
        self.assertEqual(ctrl2.effective_hotkey_bindings()["toggle_share"], "Ctrl+Alt+S")
        self.assertEqual(ctrl2.hotkey_bindings, {})


if __name__ == "__main__":
    unittest.main()
