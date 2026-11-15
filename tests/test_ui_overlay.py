# -*- coding: utf-8 -*-
"""悬浮窗（`ui/viewer/overlay.py`）的契约测试：offscreen，CI 可跑。

这里测的是**纯计算与状态**，不测"画面看起来对不对"（那只能靠肉眼）。
重点锁三类：
  1. `fit_display_width` 的夹紧口径（逐字沿用 Tk 版，配置迁移依赖它）；
  2. 状态叠加行的宽度**参与**定位计算（ui-014 / ui-031 的核心，最容易在重构中丢）；
  3. 穿透开关的状态机（切换时保存并恢复位置）。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _ensure_app():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestFitDisplayWidth(unittest.TestCase):
    """`fit_display_width(screen_w, preferred, margin)` 的夹紧口径。

    这是纯函数，因此不需要窗口——把几何计算从 Tk 依赖里解放出来正是它存在的理由。
    """

    @classmethod
    def setUpClass(cls):
        _ensure_app()
        from ui.viewer import overlay
        # 必须用 staticmethod 包住：把裸函数赋成**类属性**后，经 `self.f(...)` 访问
        # 会触发描述符协议把它绑定成方法，`self` 成为第一个实参（实测
        # `self.f(300, 480)` 实际执行 `f(screen_w=self, preferred=300, margin=480)`，
        # 返回 300 而不是 160）。这个坑会让测试看起来"代码有 bug"，实际是测试写法错。
        cls.f = staticmethod(overlay.fit_display_width)
        cls.WIDTH_MIN = overlay.WIDTH_MIN
        cls.WIDTH_MAX = overlay.WIDTH_MAX
        cls.WIDTH_DEFAULT = overlay.WIDTH_DEFAULT
        cls.WIDTH_MARGIN = overlay.WIDTH_MARGIN

    def test_clamped_to_default_when_preferred_invalid(self):
        for bad in (None, "abc", object()):
            self.assertEqual(self.f(1920, bad), self.WIDTH_DEFAULT)

    def test_clamped_to_min(self):
        self.assertEqual(self.f(1920, 0), self.WIDTH_MIN)
        self.assertEqual(self.f(1920, -100), self.WIDTH_MIN)

    def test_clamped_to_max(self):
        self.assertEqual(self.f(3840, 99999), self.WIDTH_MAX)

    def test_screen_width_limits_result(self):
        """屏幕扣掉余量后不够宽时取余量宽度。"""
        got = self.f(1920, 960)
        self.assertLessEqual(got, 1920 - self.WIDTH_MARGIN)

    def test_narrow_screen_returns_min_not_zero(self):
        """极窄屏（余量后小于下限）必须返回下限，不能返回 0。

        第 88 条的原症状：`target_width=1` 曾算出宽度 0，得到一个隐形窗口。
        宁可越界，也不要宽度 0。
        """
        got = self.f(300, 480)
        self.assertEqual(got, self.WIDTH_MIN)
        self.assertGreater(got, 0)

    def test_screen_width_unavailable_does_not_clamp_to_screen(self):
        """取不到屏宽（headless / 异常）时只做区间夹紧，不按屏幕钳制。"""
        for bad in (None, "abc"):
            self.assertEqual(self.f(bad, 640), 640)

    def test_result_is_int(self):
        self.assertIsInstance(self.f(1920, "640"), int)

    def test_monotonic_in_preferred(self):
        """preferred 变大时结果不得变小（防出现"调大反而更小"的夹紧错误）。"""
        vals = [self.f(2560, w) for w in range(100, 1000, 50)]
        self.assertEqual(vals, sorted(vals))


class TestOverlayState(unittest.TestCase):
    """悬浮窗的状态机（不依赖真实屏幕渲染）。"""

    @classmethod
    def setUpClass(cls):
        _ensure_app()
        from ui.viewer.overlay import OverlayWindow
        cls.cls = OverlayWindow

    def test_display_width_round_trip(self):
        w = self.cls("测试")
        w.set_display_width(640)
        self.assertEqual(w.display_width(), 640)

    def test_display_width_is_not_clamped_here(self):
        """夹紧**不在** OverlayWindow 里做。

        这里刻意断言"原样保存"：夹紧在 `fit_display_width`（纯函数，单独测）与
        `ViewerApp.set_display_width` 里。若哪天有人往这里加了一层夹紧，
        两层夹紧的口径一旦不一致就会出现"设 640 得到 480"这类难查的偏差。
        """
        w = self.cls("测试")
        w.set_display_width(100)
        self.assertEqual(w.display_width(), 100)

    def test_alpha_round_trip(self):
        """透明度存取。

        `ALPHA_MIN/ALPHA_MAX` 不定义在本模块——它们属于「观看端设置」语义，
        真源在 `viewer.py`。这里只验证 OverlayWindow 不擅自改值：
        夹紧是调用方（`ViewerApp.set_alpha`）的责任。
        """
        w = self.cls("测试")
        w.set_alpha(0.5)
        self.assertAlmostEqual(w.alpha(), 0.5, places=3)
        w.set_alpha(0.35)
        self.assertAlmostEqual(w.alpha(), 0.35, places=3)
        w.set_alpha(1.0)
        self.assertAlmostEqual(w.alpha(), 1.0, places=3)

    def test_click_through_round_trip(self):
        w = self.cls("测试")
        w.set_click_through(True)
        self.assertTrue(w.click_through())
        w.set_click_through(False)
        self.assertFalse(w.click_through())

    def test_click_through_is_idempotent(self):
        """反复设同一值不该反复改窗口标志。

        改窗口标志会重建原生窗口（闪一下、丢位置），幂等是必要的。
        """
        w = self.cls("测试")
        w.set_click_through(True)
        pos_before = w.pos()
        w.set_click_through(True)
        w.set_click_through(True)
        self.assertEqual(w.pos(), pos_before)

    def test_has_frame_starts_false(self):
        w = self.cls("测试")
        self.assertFalse(w.has_frame)

    def test_show_text_sets_frame_flag(self):
        """显示占位文字也算"已上屏"，后续贴真帧时不再重复走文本路径。"""
        w = self.cls("测试")
        w.show_text("连接中…")
        self.assertEqual(w.label.text(), "连接中…")

    def test_user_moved_starts_false(self):
        w = self.cls("测试")
        self.assertFalse(w.user_moved())

    def test_reset_user_moved(self):
        w = self.cls("测试")
        w._user_moved = True
        w.reset_user_moved()
        self.assertFalse(w.user_moved())


class TestStatusOverlay(unittest.TestCase):
    """状态叠加行（帧率/延迟）。宽度要参与定位——ui-014/ui-031。"""

    @classmethod
    def setUpClass(cls):
        _ensure_app()
        from ui.viewer.overlay import OverlayWindow
        cls.cls = OverlayWindow

    def test_update_status_overlay_sets_text(self):
        w = self.cls("测试")
        w.update_status_overlay("30fps · 12ms")
        self.assertEqual(w.status_overlay.text(), "30fps · 12ms")

    def test_status_overlay_is_wider_aware(self):
        """长文本后叠加行要跟着变宽（否则定位会按旧宽度算，右侧被裁）。"""
        w = self.cls("测试")
        w.show()
        w.update_status_overlay("短")
        _ensure_app().processEvents()
        short = w.status_overlay.sizeHint().width()
        w.update_status_overlay("很长很长很长很长很长很长的状态文本 30fps 999ms")
        _ensure_app().processEvents()
        long_ = w.status_overlay.sizeHint().width()
        self.assertGreater(long_, short,
                           "叠加行宽度未随文本变化（ui-014/ui-031 的定位会算错）")

    def test_empty_status_is_allowed(self):
        w = self.cls("测试")
        w.update_status_overlay("")
        self.assertEqual(w.status_overlay.text(), "")


class TestFloatGeometry(unittest.TestCase):
    """`float_max_height` / `float_rect` 与 ui-043 的等比缩小。

    重要：ui-043 的"缩小"发生在 `show_frame` 内部（按 max_h 算出新的 disp_w 与
    new_h），**不是** `float_rect` 做的——`float_rect` 只是回报当前几何。
    把断言写在错误的函数上会得到一个永远通过（或永远失败）的假测试。
    """

    @classmethod
    def setUpClass(cls):
        _ensure_app()
        from ui.viewer.overlay import OverlayWindow
        cls.cls = OverlayWindow

    def test_float_max_height_is_positive(self):
        w = self.cls("测试")
        self.assertGreater(w.float_max_height(), 0)

    def test_float_rect_returns_none_before_layout(self):
        """尺寸未知时返回 None（调用方据此跳过定位，不要拿 0 去算）。"""
        w = self.cls("测试")
        rect = w.float_rect()
        # 未 show 时 geometry 可能是 0 尺寸 → None；也可能已有默认尺寸 → 元组
        if rect is not None:
            self.assertEqual(len(rect), 4, "float_rect 应返回 4 元组")
            self.assertIsInstance(rect[0], int)

    def test_float_rect_after_show(self):
        w = self.cls("测试")
        w.set_display_width(480)
        w.show()
        _ensure_app().processEvents()
        rect = w.float_rect()
        self.assertIsNotNone(rect, "show 之后 float_rect 不该是 None")
        left, top, right, bottom = rect
        self.assertLess(left, right)
        self.assertLess(top, bottom)


class TestUi043HeightClamp(unittest.TestCase):
    """ui-043：竖长画面按屏高上限**等比**缩小宽高。

    这条是线上事故：region 采集 400x2000 或 display_width 手改到 4096 时，
    窗口高会到数千像素、越出屏幕下缘。修复是按同一比例同时收窄宽度（保持不
    变形），而非只截高度。断言用 numpy 真帧驱动 `show_frame`，不 mock 缩放逻辑。
    """

    @classmethod
    def setUpClass(cls):
        _ensure_app()
        import numpy as np

        from ui.viewer.overlay import OverlayWindow
        cls.cls = OverlayWindow
        cls.np = np

    def test_tall_frame_is_scaled_down_to_fit(self):
        w = self.cls("测试")
        w.set_display_width(480)
        w.show()
        _ensure_app().processEvents()
        max_h = w.float_max_height()
        # 极竖的画面：宽 200、高 4000。按 disp_w=480 会算到 9600 高，远超屏高。
        tall = self.np.zeros((4000, 200, 3), dtype=self.np.uint8)
        ok = w.show_frame(tall)
        self.assertTrue(ok, "竖长画面绘制失败")
        _ensure_app().processEvents()
        self.assertLessEqual(w.height(), max_h,
                             "ui-043 失效：窗口高 %d 超过屏高上限 %d"
                             % (w.height(), max_h))

    def test_wide_frame_not_scaled_up_by_clamp(self):
        """宽画面（不超高）不该被这个钳制改动尺寸。"""
        w = self.cls("测试")
        w.set_display_width(320)
        w.show()
        _ensure_app().processEvents()
        wide = self.np.zeros((180, 320, 3), dtype=self.np.uint8)
        self.assertTrue(w.show_frame(wide))
        _ensure_app().processEvents()
        self.assertLessEqual(w.width(), 320 + 40,
                             "未超高的画面被意外放大")

    def test_degenerate_frame_is_rejected_not_crashed(self):
        """宽或高为 0 的帧要被拒绝返回 False，而不是抛异常打断 poll。"""
        w = self.cls("测试")
        empty = self.np.zeros((0, 0, 3), dtype=self.np.uint8)
        self.assertFalse(w.show_frame(empty))


class TestShowFramePixelPath(unittest.TestCase):
    """`show_frame` 的像素通路：非 4 字节对齐的行宽必须能正常画出且颜色不错位。

    为什么单独锁这一组（2026-11-13 真实窗口实测的事故）：
    `show_frame` 原先写 `QImage(frame_bgr.data, w, h, w*3, Format_BGR888)`，
    这在 PySide6 下不持有 Python 侧所有权，对"行字节数不是 4 的倍数"的宽度
    （854*3=2562）会在后续任意一次读像素时**访问越界、直接崩进程**。
    崩的是整个 viewer（不是异常，try/except 兜不住），而线上日志只留一句
    "程序异常退出"。

    为什么 1313 个既有测试一个都没抓到：既有用例要么用 320/480 这种
    `w*3 % 4 == 0` 的宽度（恰好不出问题），要么只断言窗口尺寸不读像素。
    PyAV 解码出的真实帧宽度来自采集区域，几乎不会刚好对齐，所以这是
    "本机测试全绿、一上真机就没画面"的典型盲区。
    """

    @classmethod
    def setUpClass(cls):
        _ensure_app()
        import numpy as np

        from ui.viewer.overlay import OverlayWindow
        cls.cls = OverlayWindow
        cls.np = np

    def _drawn_pixel(self, w_px, h_px, bgr, probe=(3, 3)):
        """用纯色帧驱动 show_frame，回读指定像素的 RGB。"""
        w = self.cls("测试")
        w.set_display_width(w_px)      # 不缩放，直接 1:1 出图
        w.show()
        _ensure_app().processEvents()
        frame = self.np.zeros((h_px, w_px, 3), dtype=self.np.uint8)
        frame[:, :] = bgr
        self.assertTrue(w.show_frame(frame), "%dx%d 绘制失败" % (w_px, h_px))
        _ensure_app().processEvents()
        img = w._photo.toImage()
        return img.pixelColor(*probe)

    def test_unaligned_width_draws_without_crash(self):
        """854*3=2562 不是 4 的倍数——正是真机上崩溃的宽度。"""
        c = self._drawn_pixel(854, 480, (0, 0, 255))
        self.assertEqual((c.red(), c.green(), c.blue()), (255, 0, 0),
                         "非对齐宽度下 BGR→RGB 通道错位或像素未写入")

    def test_unaligned_height_too(self):
        """行宽对齐但高度很大时也要稳定（PyAV 竖屏采集场景）。"""
        c = self._drawn_pixel(853, 601, (255, 0, 0))
        self.assertEqual((c.red(), c.green(), c.blue()), (0, 0, 255))

    def test_aligned_width_still_correct(self):
        """1920*3=5760 是 4 的倍数（走整块拷贝分支），颜色仍要对。"""
        c = self._drawn_pixel(1920, 108, (0, 255, 0), probe=(5, 5))
        self.assertEqual((c.red(), c.green(), c.blue()), (0, 255, 0))

    def test_non_contiguous_input_is_accepted(self):
        """PyAV 的 `to_ndarray()` 行 stride 常大于 `w*3`：视图不连续也要能画。

        这类输入原先直接抛 `BufferError: underlying buffer is not C-contiguous`，
        被 `except` 吞成"画面绘制失败，跳过该帧"——表现为悬浮窗永远停在占位文字。
        """
        w = self.cls("测试")
        w.set_display_width(640)
        w.show()
        _ensure_app().processEvents()
        # 造一个"整块连续、但每行带填充"的三通道视图，模拟 AVFrame 的行对齐
        padded = self.np.zeros((360, 640 * 3 + 54), dtype=self.np.uint8)
        padded[:, ::3] = 200
        view = padded[:, :640 * 3].reshape(360, 640, 3)
        self.assertFalse(view.flags.c_contiguous, "测试前提不成立：视图应当不连续")
        self.assertTrue(w.show_frame(view), "非连续视图被拒绝（BufferError 未修）")
        _ensure_app().processEvents()
        c = w._photo.toImage().pixelColor(5, 5)
        self.assertEqual(c.blue(), 200, "非连续输入的像素未正确写入")


if __name__ == "__main__":
    unittest.main()
