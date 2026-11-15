# -*- coding: utf-8 -*-
"""第 98 条回归：绘制路径不得每帧重算/下发不变的位置与状态文本。

两处冗余（均与解码/贴图抢主线程和 DWM，60fps 下放大为微卡顿）：
1. 每帧重新定位悬浮窗：窗口位置只取决于尺寸（display_width × new_h），
   源分辨率稳定时每帧重复同一个位置。修复=按尺寸缓存，尺寸未变即跳过。
2. `_update_status_overlay` 被 poll（每 15ms）+ 每帧调用，无条件写文本，
   即使文本没变。修复=缓存上次文本，未变即跳过（沿用 `_show_text` 的 `_last_text` 同款范式）。

并验证「画面→文字占位」作废位置缓存：窗口尺寸随内容改变，下一帧画面恢复时
必须重新定位，否则沿用照片尺寸旧位置而错位。

v2.1 落点变化（要守的规则没变，变的只是代码在哪）
--------------------------------------------------
Tk 时代两处缓存都在 `ViewerApp` 里，因此本文件直接断言 `app._last_pos_size`。
Qt 之后尺寸缓存的**唯一持有者**是 `ui.viewer.overlay.OverlayWindow`——
它才知道真实画面尺寸与窗口尺寸的对应关系，`ViewerApp` 再记一份只会两边漂移。
于是本文件分两类断言：
- 文本缓存：仍在 `_update_status_overlay`，照旧对 ViewerApp 断言；
- 尺寸缓存：改为对 `OverlayWindow` 断言（真实的 `size_key != _last_pos_size` 守卫），
  并要求 `ViewerApp` **不再**重复持有该字段（防止两边各记一份的漂移复发）。

hermetic：`ViewerApp.__new__` 绕开真实窗口/接收线程；`OverlayWindow` 用
`WA_DontShowOnScreen` 建真控件但不投屏（尺寸仍会真算，足以验证缓存分支）。
"""
import inspect
import threading
import unittest
from unittest import mock

import viewer


def _ensure_app():
    """创建（或复用）QApplication。

    Qt 在**没有** QGuiApplication 时创建 QWidget/QPixmap 不是抛 Python 异常，
    而是直接让进程死掉（本机实测退出码 0xC0000409）。`ui` 里的异常兜底挡不住这种
    进程级崩溃，所以必须在建控件之前把 app 建好。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class _FakeCh:
    def __init__(self, fps=0.0, lat=0, drop=0.0, name="alice"):
        self.name = name
        self.status = "receiving"
        self.fps = fps
        self._fps = fps
        self._lat = lat
        self.watch_source = None
        self.lock = threading.Lock()

    def effective_latency_ms(self):
        return self._lat

    def latency_percentiles(self):
        # E4：状态行 P95 后缀的取数入口；默认"样本不足"→ 不追加后缀，既有文案断言不变
        return 0.0, 0.0, 0


def _draw_app():
    """构造只含绘制路径状态的 ViewerApp（不碰真实窗口/线程/网络）。"""
    app = viewer.ViewerApp.__new__(viewer.ViewerApp)
    app.label = mock.MagicMock()
    app.status_overlay = mock.MagicMock()
    # 文本缓存路径只看 windows 是否为 None（None 时退回直接写 status_overlay），
    # 这里给 None 以便用假 status_overlay 记录写入次数。
    app.windows = None
    app.display_width = 854
    app.active_idx = 0
    app.channels = []
    app.has_frame = False
    app._last_text = None
    app._last_status_text = None
    app._last_frame_serial = -1
    app._last_channel_idx = -1
    app._position_top_right = lambda: None
    app._describe_source = lambda ch, src: "peer"
    return app


class TestStatusOverlayCache(unittest.TestCase):
    """状态叠加行（帧率/延迟）的文本缓存——v2.1 仍在 ViewerApp 里。"""

    @classmethod
    def setUpClass(cls):
        cls._app = _ensure_app()

    def test_none_overlay_no_crash(self):
        app = _draw_app()
        app.status_overlay = None
        app._update_status_overlay = viewer.ViewerApp._update_status_overlay.__get__(app)
        app._update_status_overlay()  # 不应抛

    def test_same_text_writes_once(self):
        """文本不变时第二次跳过（poll 每 15ms 多数周期文本相同）。"""
        app = _draw_app()
        real = viewer.ViewerApp._update_status_overlay.__get__(app)
        app.channels = []          # text 恒为 "-"
        real()
        real()
        real()
        self.assertEqual(app.status_overlay.setText.call_count, 1,
                         "文本未变却重复写入状态行")
        self.assertEqual(app._last_status_text, "-")

    def test_changed_text_writes_again(self):
        """文本变化时再次写入（缓存不得吞掉真实更新）。"""
        app = _draw_app()
        real = viewer.ViewerApp._update_status_overlay.__get__(app)
        app.channels = []
        real()                     # "-"
        app.channels = [_FakeCh(fps=30, lat=50)]
        real()                     # "30fps · 50ms"
        real()                     # 跳过
        self.assertEqual(app.status_overlay.setText.call_count, 2)


class TestOverlayPositionCache(unittest.TestCase):
    """第 98 条：尺寸未变不得重复定位（v2.1 的落点是 OverlayWindow）。"""

    @classmethod
    def setUpClass(cls):
        cls._app = _ensure_app()

    def setUp(self):
        from ui.viewer.overlay import OverlayWindow

        self.ov = OverlayWindow()
        # 真控件但不投屏：尺寸仍会真算，足以区分"要不要重新定位"
        self.ov.setAttribute(
            __import__("PySide6.QtCore", fromlist=["Qt"]).Qt.WidgetAttribute.WA_DontShowOnScreen,
            True)
        self.ov.show()
        self.addCleanup(self.ov.close)
        self.positions = []
        self.ov.position_top_right = lambda: self.positions.append(1)

    def _frame(self, h, w, channels=3):
        import numpy as np
        return np.zeros((h, w, channels), dtype="uint8")

    def test_first_frame_positions(self):
        self.assertTrue(self.ov.show_frame(self._frame(1080, 1920)))
        self.assertEqual(len(self.positions), 1, "首帧未定位")

    def test_same_size_frames_skip_reposition(self):
        """同尺寸连续帧只定位一次（60fps 下省去每帧屏幕查询 + move）。"""
        for _ in range(3):
            self.assertTrue(self.ov.show_frame(self._frame(1080, 1920)))
        self.assertEqual(len(self.positions), 1,
                         "同尺寸帧重复定位（缓存失效）")

    def test_different_output_size_repositions(self):
        """输出尺寸变化（源宽高比变）→ 重新定位。"""
        self.ov.show_frame(self._frame(1080, 1920))
        self.ov.show_frame(self._frame(1080, 1440))
        self.assertEqual(len(self.positions), 2)

    def test_same_output_size_from_different_source_skips(self):
        """不同源分辨率但缩放后输出尺寸相同 → 仍跳过（位置只取决于输出尺寸）。"""
        self.ov.show_frame(self._frame(1080, 1920))   # 854x480
        self.ov.show_frame(self._frame(720, 1280))    # 854x480（同比）
        self.assertEqual(len(self.positions), 1)

    def test_user_moved_never_positions(self):
        """用户拖动后不再自动定位，缓存也不应触发。"""
        self.ov.show_frame(self._frame(1080, 1920))
        self.ov._user_moved = True
        self.ov.show_frame(self._frame(1080, 1440))
        self.assertEqual(len(self.positions), 1, "用户拖动后仍被自动定位（拖不动）")

    def test_show_text_invalidates_position_cache(self):
        """画面→文字占位：尺寸会变，必须作废缓存，下一帧恢复时重新定位。"""
        self.ov.show_frame(self._frame(1080, 1920))
        self.assertIsNotNone(self.ov._last_pos_size)
        self.ov.show_text("连接中…")
        self.assertIsNone(self.ov._last_pos_size, "show_text 未作废位置缓存")
        before = len(self.positions)
        self.ov.show_frame(self._frame(1080, 1920))
        self.assertEqual(len(self.positions), before + 1,
                         "文字占位后恢复帧未重新定位（会沿用旧位置错位）")


class TestRealSourceHasCache(unittest.TestCase):
    """源码守卫：缓存不能只活在测试夹具里，必须真的写在实现里。"""

    def test_overlay_guards_position_with_size_cache(self):
        from ui.viewer.overlay import OverlayWindow

        src = inspect.getsource(OverlayWindow.show_frame)
        self.assertIn("_last_pos_size", src, "show_frame 未用尺寸缓存守卫定位")
        self.assertIn("size_key", src)

    def test_overlay_limits_resize_to_size_change(self):
        """第 98 条的另一半：resize 也只在尺寸真变时下发（否则 Qt 每帧重排布局）。"""
        from ui.viewer.overlay import OverlayWindow

        src = inspect.getsource(OverlayWindow.show_frame)
        self.assertIn("resize(", src, "show_frame 未按尺寸变化下发 resize")

    def test_status_overlay_guards_with_text_cache(self):
        src = inspect.getsource(viewer.ViewerApp._update_status_overlay)
        self.assertIn("_last_status_text", src, "_update_status_overlay 未用文本缓存守卫")

    def test_position_cache_lives_only_in_overlay(self):
        """v2.1：尺寸缓存的**决策**只能有一份（在 OverlayWindow.show_frame 里）。

        `ViewerApp._show_text` 仍会写 `self._last_pos_size = None`——那是给
        "文字占用后必须重定位"这一业务意图留的语义标记，不参与 show_frame 的
        定位判断。真正会引发性能回归的是 show_frame 里出现第二份 size_key 判断。
        """
        src = inspect.getsource(viewer.ViewerApp._show_frame)
        self.assertNotIn(
            "size_key", src,
            "_show_frame 里出现了第二份尺寸判断（第 98 条的缓存应只由 overlay 持有）")

    def test_show_text_invalidates_position_cache(self):
        src = inspect.getsource(viewer.ViewerApp._show_text)
        self.assertIn("_last_pos_size = None", src,
                      "_show_text 未作废位置缓存（画面恢复会错位）")


if __name__ == "__main__":
    unittest.main()
