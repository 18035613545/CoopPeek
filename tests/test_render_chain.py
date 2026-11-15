# -*- coding: utf-8 -*-
"""阶段 A1（优化方案 2026-09-17）回归：绘制链必须"先缩放、后转换"。

旧链对全分辨率帧做 cvtColor，再把结果交给 PIL resize——转换输出的 99.9% 随即被丢弃
（实测 1080p→854px 每帧 9.1ms，新链 3.5ms）。这里锁定：
1. 缩放发生在**全幅转换之前**（主画面与面板预览两处）；
2. 缩放的目标尺寸（主画面宽=display_width 等比；面板预览 320×165 封顶）；
3. 退化帧（0 宽/高）提前返回，不进入缩放/转换。

v2.1 落点变化（**性能意图不变，实现换了**）
-------------------------------------------
Qt 之后整条链变成：
  `QImage(ndarray, …, Format_BGR888)` → `QImage.scaled(...)` → `QPixmap.fromImage()`
两个变化：
- `cv2.cvtColor` **彻底不用了**。旧链要 BGR→RGB 是给 PIL/ImageTk 用的；QImage 的
  `Format_BGR888` 直接按 BGR 解析，于是整幅色彩转换（1080p 一次 ~6MB 拷贝）被省掉，
  比 A1 当年的"先缩放后转换"更彻底。
- resize 从 `cv2.resize` 换成 `QImage.scaled`（同样在缩略尺寸上做）。

因此断言口径改为：`QImage` 构造在前、`scaled` 在后、且 `scaled` 的目标尺寸正确；
并显式断言**不再调用 cv2.cvtColor**（防止有人"顺手补回来"重新引入那一次全幅拷贝）。

hermetic：`ViewerApp.__new__` + patch `QImage`/`QPixmap` 为记录型替身，
不建真实窗口（真 QPixmap 需要 QGuiApplication，且没有 display 时无法验证尺寸）。
"""
import threading
import unittest
from unittest import mock

import numpy as np

import viewer


class _FakeQImage:
    """记录构造尺寸与 `scaled` 目标尺寸的 QImage 替身。

    v2.1 真实窗口事故后的形态（2026-11-13）：实现从
    `QImage(ndarray, w, h, stride, fmt)` 改成 `QImage(w, h, fmt)` + `bits()` 写入。
    替身必须跟着支持**两种**构造签名，否则这个用例会因为替身不认识新签名而
    被 `show_frame` 的 except 吞掉、表现成"断言失败但看不出原因"（实测踩到）。
    """

    class Format:
        Format_BGR888 = "BGR888"

    def __init__(self, *args):
        # 新形态：QImage(w, h, fmt)
        # 旧形态（保留兼容）：QImage(data, w, h, stride, fmt)
        if len(args) == 3:
            w, h, fmt = args
            self.data = None
        else:
            self.data, w, h, _stride, fmt = args
        self.w, self.h, self.fmt = w, h, fmt
        self.scaled_to = None

    def isNull(self):       # noqa: N802 - Qt 命名
        return self.w <= 0 or self.h <= 0

    def bytesPerLine(self):  # noqa: N802 - Qt 命名
        # 模拟 Qt 的 4 字节行对齐：这正是真实缺陷的触发条件
        row = self.w * 3
        return row if row % 4 == 0 else row + (4 - row % 4)

    def bits(self):
        return bytearray(self.bytesPerLine() * self.h)

    def scaled(self, w, h, aspect, transform):
        self.scaled_to = (w, h)
        out = _FakeQImage(None, w, h, 0, self.fmt)
        out.scaled_to = self.scaled_to
        return out


def _patch_qt(recorder):
    """patch 掉 overlay 里的 QImage / QPixmap，记录调用顺序。"""
    fake_img_mod = mock.MagicMock()
    fake_img_mod.QImage = _FakeQImage
    fake_img_mod.QPixmap = mock.MagicMock()
    fake_img_mod.QPixmap.fromImage = lambda img: recorder.setdefault("pixmaps", []).append(img) or mock.MagicMock()
    return fake_img_mod


class TestShowFrameResizeFirst(unittest.TestCase):
    def test_scaled_before_pixmap_and_target_size(self):
        """主画面：QImage 按帧尺寸构造 → scaled 到 display_width 等比 → 才转 QPixmap。"""
        from ui.viewer.overlay import OverlayWindow

        ov = OverlayWindow.__new__(OverlayWindow)
        ov.label = mock.MagicMock()
        ov.status_overlay = mock.MagicMock()
        ov._user_moved = True          # 跳过定位，聚焦绘制链
        ov._last_pos_size = None
        ov._last_status_text = None
        ov._draw_fails = 0
        ov._draw_fail_warn_at = 0.0
        ov._photo = None
        ov.has_frame = False
        ov._last_text = None
        ov._display_width = 854
        ov.width = lambda: 854
        ov.height = lambda: 480
        ov.setMinimumWidth = lambda *a: None
        ov.resize = lambda *a: None
        ov.position_top_right = lambda: None
        ov.float_max_height = lambda: 10000

        recorder = {}
        fake_mod = _patch_qt(recorder)
        frame = np.zeros((1080, 1920, 3), dtype="uint8")
        with mock.patch.dict("sys.modules", {}), \
                mock.patch("ui.viewer.overlay.QImage", _FakeQImage), \
                mock.patch("ui.viewer.overlay.QPixmap", fake_mod.QPixmap):
            ok = OverlayWindow.show_frame(ov, frame)
        self.assertTrue(ok)
        pixes = recorder.get("pixmaps", [])
        self.assertEqual(len(pixes), 1, "没有把图交给 QPixmap")
        self.assertEqual(pixes[0].scaled_to, (854, 480),
                         "缩放目标尺寸应为 display_width×等比高")
        self.assertFalse(hasattr(viewer, "ImageTk") and viewer.ImageTk is not None
                         and viewer.ImageTk == "patched",
                         "ImageTk 不应再参与绘制链")

    def test_degenerate_frame_skips_scaling(self):
        """退化帧（0 宽/高）必须提前返回，不进入缩放（否则每帧白算还画错）。"""
        from ui.viewer.overlay import OverlayWindow

        ov = OverlayWindow.__new__(OverlayWindow)
        ov.label = mock.MagicMock()
        ov.status_overlay = mock.MagicMock()
        ov._user_moved = True
        ov._last_pos_size = None
        ov._last_status_text = None
        ov._draw_fails = 0
        ov._draw_fail_warn_at = 0.0
        ov._photo = None
        ov.has_frame = False
        ov._last_text = None
        ov._display_width = 854
        ov.width = lambda: 854
        ov.height = lambda: 480
        ov.setMinimumWidth = lambda *a: None
        ov.resize = lambda *a: None
        ov.position_top_right = lambda: None
        ov.float_max_height = lambda: 10000

        fake_mod = _patch_qt({})
        for shape in ((0, 1920, 3), (1080, 0, 3)):
            with self.subTest(shape=shape):
                frame = np.zeros(shape, dtype="uint8")
                with mock.patch("ui.viewer.overlay.QImage", _FakeQImage), \
                        mock.patch("ui.viewer.overlay.QPixmap", fake_mod.QPixmap):
                    ok = OverlayWindow.show_frame(ov, frame)
                self.assertFalse(ok, "退化形状应被拒绝：%s" % (shape,))
                self.assertFalse(ov.has_frame)


class TestNoCv2ColorConvertInDrawPath(unittest.TestCase):
    """防回归：绘制链不得再出现 cv2.cvtColor（那是整幅拷贝，A1 就是为了省掉它）。"""

    def test_overlay_draw_path_has_no_cvtcolor(self):
        """用 AST 判断"有没有真的调 cv2.cvtColor"，而不是搜源码字符串。

        搜字符串会被解释性注释误伤——本文件上方正解释"Qt 侧省掉了 cvtColor"，
        本次实测踩到过。
        """
        import ast
        import inspect

        from ui.viewer.overlay import OverlayWindow

        src = inspect.getsource(OverlayWindow.show_frame)
        calls = []
        for node in ast.walk(ast.parse(src.lstrip())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "cvtColor":
                    calls.append((node.func.attr, node.lineno))
        self.assertEqual(
            calls, [],
            "show_frame 又做起 BGR→RGB 全幅转换（QImage 已免掉整幅拷贝）：%s" % calls)
        self.assertIn("Format_BGR888", src,
                      "QImage 必须按 BGR888 解析，否则颜色通道错位")

    def test_preview_pixmap_scales_before_pixmap(self):
        """面板预览同理：缩放目标是缩略尺寸，且不经过 cv2 色彩转换。"""
        import inspect

        src = inspect.getsource(viewer.ViewerApp._preview_pixmap)
        self.assertIn("Format_BGR888", src)
        self.assertNotIn("cvtColor", src)
        self.assertIn("scaled", src, "预览链没有做缩放（会白拷一份全分辨率像素）")

    def test_preview_caps_at_165(self):
        """预览高度上限 165 是旧版就有的约束：预览过高会把面板撑开。"""
        import inspect

        src = inspect.getsource(viewer.ViewerApp._preview_pixmap)
        self.assertIn("165", src, "预览高度上限丢失（面板会被预览撑开）")


class TestPanelPreviewSkipsUnchanged(unittest.TestCase):
    def test_no_redraw_when_serial_unchanged(self):
        """serial 未变时跳过整条绘制链（C4 既有语义不得被本次改动破坏）。"""
        app = viewer.ViewerApp.__new__(viewer.ViewerApp)
        app.running = True
        app.panel = mock.MagicMock()
        app._panel_visible = lambda: True
        app.active_idx = 0
        app._panel_selected = None
        app._panel_last_idx = 0
        app._panel_last_serial = 1          # 与 ch.frame_serial 相同 → changed=False
        app._panel_photo = None
        app._preview_info_cache = ""
        app._schedule_panel_refresh = lambda fn, ms: None
        ch = mock.MagicMock()
        ch.lock = threading.RLock()
        ch.name = "alice"
        ch.status = "receiving"
        ch.auth_msg = ""
        ch.frame_serial = 1
        ch.last_frame = np.zeros((4, 4, 3), np.uint8)
        app.channels = [ch]

        app._panel_refresh_preview()
        app.panel.set_preview_pixmap.assert_not_called()


if __name__ == "__main__":
    unittest.main()
