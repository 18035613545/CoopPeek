"""A4 §3.2（第 132 条）：viewer poll 空闲退避 15→33→50ms 封顶。

桩 Poller 记录每轮被下发的间隔，注入"有帧/无帧"序列，断言：
  - 已连上（receiving）且无新帧 → 15, 33, 50, 50 …
  - 收到新帧即重置回 15；
  - 连接中/重连/认证/无频道等"需要灵敏"的状态不退避。

v2.1：续排机制由 Tk 的 `root.after(ms, ...)` 改成 `QTimer`（`Poller`），
退避值必须显式 `setInterval` 才会生效——否则 `_poll_idle_ms` 只是个数，
每 15ms 照跑（退避静默失效）。因此观察点从"root.after 的参数"改为
"poller.set_idle_interval 的参数"，断言的内容（15/33/50 序列）完全不变。

hermetic：ViewerApp.__new__ 绕开真实窗口与 QTimer。
"""
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import viewer


class _Poller:
    """记录 set_idle_interval 调用的桩（对应 Tk 时代的 root.after 记录器）。"""

    def __init__(self):
        self.calls = []

    def set_idle_interval(self, ms):
        self.calls.append(ms)


class _Ch:
    def __init__(self, status="receiving"):
        self.lock = threading.Lock()
        self.frame_serial = 0
        self.last_frame = None
        self.status = status


def _app(status="receiving", with_channel=True):
    app = viewer.ViewerApp.__new__(viewer.ViewerApp)
    app.running = True
    app._poller = _Poller()
    app._poll_idle_ms = 15
    app.channels = [_Ch(status)] if with_channel else []
    app.active_idx = 0
    app._last_channel_idx = 0
    app._last_frame_serial = 0
    # ui-002（2026-09-18）：poll 判据新增状态维度，桩需同步簿记（与真实 _show_* 一致）
    app._last_channel_status = status
    app._drain_ui_queue = lambda: None
    app._sync_hotkey_notice_once = lambda: None
    app._process_cred_requests = lambda: None
    app._check_share_sessions = lambda: None
    app._show_text = lambda *a: None
    app._update_status_overlay = lambda: None

    def _show_frame(f, s):
        # 真实 _show_frame 会更新这两处簿记（poll 据此判断"无新帧"）
        app._last_frame_serial = s
        app._last_channel_idx = app.active_idx

    app._show_frame = _show_frame
    return app


def _poll_once(app, new_frame=False):
    """跑一轮 poll，返回本轮被下发给 QTimer 的间隔（ms）。"""
    if new_frame and app.channels:
        ch = app.channels[app.active_idx]
        with ch.lock:
            ch.frame_serial += 1
            ch.last_frame = "IMG"
    app.poll()
    return app._poller.calls[-1]


class TestPollBackoff(unittest.TestCase):
    """退避序列。

    v2.1 的观察点偏移一拍（不是行为回归）：旧版 `poll` 先 `root.after(下一拍)` 再
    处理本拍，所以记录到的是"本拍用的间隔"；Qt 版由 `Poller` 定时器驱动，`poll`
    处理完本拍才把新间隔写回 QTimer，因此 `calls[-1]` 记的是"本拍算出的下一拍间隔"。
    两者对同一段退避逻辑的描述一致，只是取号时机不同。
    """

    def test_idle_seq_15_33_50_capped(self):
        app = _app()
        seq = [_poll_once(app) for _ in range(5)]
        # 首拍 15（初始值）→ 逐级退避到 50 后封顶
        self.assertEqual(seq, [33, 50, 50, 50, 50])
        self.assertEqual(app._poll_idle_ms, 50)

    def test_first_poll_starts_from_15(self):
        """初始灵敏度：首拍下发前 `_poll_idle_ms` 必须是 15（收帧要快）。"""
        app = _app()
        self.assertEqual(app._poll_idle_ms, 15)
        _poll_once(app)
        self.assertEqual(app._poll_idle_ms, 33, "首拍之后应退避到 33")

    def test_new_frame_resets_to_15(self):
        app = _app()
        _poll_once(app)
        _poll_once(app)
        self.assertEqual(app._poll_idle_ms, 50)      # 已退避两级
        _poll_once(app, new_frame=True)              # 收帧即重置
        self.assertEqual(app._poll_idle_ms, 15)
        self.assertEqual(_poll_once(app), 33)        # 复位后重新逐级退避

    def test_reset_then_idle_reescalates(self):
        app = _app()
        _poll_once(app)                              # 15 → 33
        _poll_once(app, new_frame=True)              # 重置 15
        seq = [_poll_once(app) for _ in range(3)]
        self.assertEqual(seq, [33, 50, 50])

    def test_non_receiving_status_stays_15(self):
        for status in ("connecting", "auth", "disconnected"):
            app = _app(status=status)
            seq = [_poll_once(app) for _ in range(4)]
            self.assertEqual(seq, [15, 15, 15, 15],
                             "status=%s 不应退避" % status)

    def test_no_channel_stays_15(self):
        app = _app(with_channel=False)
        seq = [_poll_once(app) for _ in range(3)]
        self.assertEqual(seq, [15, 15, 15])

    def test_channel_source_switch_resets(self):
        app = _app()
        _poll_once(app)
        _poll_once(app)
        self.assertEqual(app._poll_idle_ms, 50)
        app._refresh_overlay()                       # 切频道立即刷新路径
        self.assertEqual(app._poll_idle_ms, 15)


if __name__ == "__main__":
    unittest.main()
