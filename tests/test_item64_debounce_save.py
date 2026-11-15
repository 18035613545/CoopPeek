# -*- coding: utf-8 -*-
"""第 64 条回归：拖动滑块不得每次都全盘写配置。

旧路径：ttk.Scale 的 command 在拖动过程中连续触发（一次拖动几十到上百次），
set_display_width/set_alpha 每次都 save_config 整份 JSON（写 tmp + os.replace）→
拖动卡顿、设置按像素级持久化。

修复：四个 setter（display_width/alpha/click_through/panel_topmost）改调 _schedule_save，
去抖 500ms——每次改动重置定时器，只在停手 0.5s 后落盘一次；退出时
quit()/mainloop finally 调 _flush_pending_save 兜底，避免最后一次改动丢失。
画面重绘（_refresh_overlay）与 -alpha/穿透的 win32 效果仍即时。

v2.1：去抖定时器由 `root.after(500)` 换成 `Poller.schedule_save()`（QTimer 单次）。
**规则一条没变**，变的是三件事：
1. 记录点从 FakeRoot 换成 FakePoller（schedule_save / cancel_save 各一次）；
2. "重置定时器"不再靠 after_cancel 旧句柄，而由 QTimer 的 `start()` 重启实现——
   因此不再断言"取消了几次"，改断言"schedule_save 被调了几次 + 最终只落盘一次"；
3. `_schedule_save` 在**没有** poller 时会立即落盘（宁可多写一次，也不丢改动），
   旧口径是"没有 root 就完全不排程也不写"。这条差异是**有意的行为改进**，
   因此对应的用例改为断言"不丢改动"，并改名说明它守的是"不能丢"而不是"不能写"。

hermetic：用 __new__ 构造 ViewerApp，FakePoller 记录调用并可手动 fire，
patch viewer.save_config 统计真实落盘次数，绕开真实窗口/采集/win32。
"""
import unittest
from unittest import mock

import viewer


class FakePoller:
    """记录 `schedule_save` / `cancel_save`，并可手动触发到期回调。"""

    def __init__(self):
        self.schedule_count = 0
        self.cancel_count = 0
        self.fired = 0

    def schedule_save(self):
        self.schedule_count += 1       # QTimer.start() 天然重置，不需要外部 cancel

    def cancel_save(self):
        self.cancel_count += 1

    def fire(self, app):
        """模拟 0.5s 到期：Poller 会调 `save_due` → app._flush_save。"""
        self.fired += 1

        class _Evt:
            def connect(self, fn):
                fn()                   # save_due 直连 _flush_save

        return _Evt()


def _app(poller=None):
    app = viewer.ViewerApp.__new__(viewer.ViewerApp)
    app.root = None
    app._poller = poller
    app.cfg = {"viewer": {}}
    app._save_after_id = None
    app.label = None
    app.panel = None
    app.windows = None
    app.display_width = 320
    app.alpha = 1.0
    app.click_through = False
    app.panel_topmost = False
    # 隔离与去抖无关的副作用：重绘 / win32 穿透
    app._refresh_overlay = lambda: None
    app.apply_click_through = lambda: None
    return app


class TestSliderDragCoalesces(unittest.TestCase):
    def test_rapid_display_width_calls_save_once(self):
        """一次拖动（50 个连续刻度）只落盘一次，且落的是最终值。"""
        poller = FakePoller()
        app = _app(poller)
        with mock.patch("viewer.save_config") as save:
            for v in range(160, 660, 10):
                app.set_display_width(v)
            self.assertEqual(save.call_count, 0)      # 拖动过程中尚未落盘
            self.assertEqual(poller.schedule_count, 50, "每次改动都应重排定时器")
            app._flush_save()                          # 0.5s 到期
            self.assertEqual(save.call_count, 1)       # 只写一次
        self.assertEqual(app.cfg["viewer"]["display_width"], 650)  # 落盘的是最终值

    def test_rapid_alpha_calls_save_once(self):
        poller = FakePoller()
        app = _app(poller)
        with mock.patch("viewer.save_config") as save:
            for v in range(30, 101, 5):
                app.set_alpha(v / 100.0)
            self.assertEqual(save.call_count, 0)
            app._flush_save()
            self.assertEqual(save.call_count, 1)
        self.assertAlmostEqual(app.cfg["viewer"]["alpha"], 1.0)

    def test_each_change_resets_timer_not_stacks(self):
        """N 次改动只留 1 个到期落盘（QTimer.start 重启，不会堆 N 个回调）。"""
        poller = FakePoller()
        app = _app(poller)
        with mock.patch("viewer.save_config") as save:
            for v in (200, 300, 400):
                app.set_display_width(v)
            self.assertEqual(poller.schedule_count, 3, "每次改动都应重排")
            self.assertEqual(save.call_count, 0, "未到期不应落盘")
            app._flush_save()
            self.assertEqual(save.call_count, 1, "三次改动应合并为一次落盘")

    def test_no_double_save_when_flush_twice(self):
        """到期后再 flush 不得重复写（_save_after_id 已清）。"""
        poller = FakePoller()
        app = _app(poller)
        with mock.patch("viewer.save_config") as save:
            app.set_display_width(480)
            app._flush_save()
            self.assertEqual(save.call_count, 1)
            app._flush_save()
            self.assertEqual(save.call_count, 1)


class TestFlushOnExit(unittest.TestCase):
    def test_flush_pending_saves_and_cancels(self):
        poller = FakePoller()
        app = _app(poller)
        with mock.patch("viewer.save_config") as save:
            app.set_display_width(480)
            self.assertEqual(save.call_count, 0)
            self.assertTrue(app._save_after_id)
            app._flush_pending_save()                  # 退出兜底
            self.assertEqual(save.call_count, 1)       # 立即落盘
            self.assertEqual(poller.cancel_count, 1)   # 取消未到期的定时器
            self.assertIsNone(app._save_after_id)

    def test_flush_is_noop_when_nothing_pending(self):
        poller = FakePoller()
        app = _app(poller)
        with mock.patch("viewer.save_config") as save:
            app._flush_pending_save()                  # 无挂起 → 不写
            self.assertEqual(save.call_count, 0)

    def test_flush_after_fire_is_noop(self):
        """定时器已到期落盘后，退出兜底不应重复写。"""
        poller = FakePoller()
        app = _app(poller)
        with mock.patch("viewer.save_config") as save:
            app.set_display_width(480)
            app._flush_save()                          # 到期
            self.assertEqual(save.call_count, 1)
            app._flush_pending_save()
            self.assertEqual(save.call_count, 1)


class TestNoPollerStillSaves(unittest.TestCase):
    """没有主循环（poller 未装配）时不得**丢改动**。

    v2.1 的口径与 Tk 时代相反，这是有意的：旧版 `root` 为 None 时既不排程也不写，
    滑块改完的配置随进程消失（用户看不到任何提示）。现在退化为"立即落盘"——
    宁可多写一次，也不要让设置静默丢失。
    """

    def test_schedule_save_falls_back_to_immediate_write(self):
        app = _app(None)
        with mock.patch("viewer.save_config") as save:
            app.set_display_width(480)
            self.assertEqual(save.call_count, 1, "无 poller 时应立即落盘，而不是丢改动")
            self.assertIsNone(app._save_after_id)

    def test_flush_pending_without_poller_is_safe(self):
        app = _app(None)
        with mock.patch("viewer.save_config") as save:
            app._flush_pending_save()                  # 不应抛
            self.assertEqual(save.call_count, 0)


if __name__ == "__main__":
    unittest.main()
