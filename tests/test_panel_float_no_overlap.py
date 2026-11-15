# -*- coding: utf-8 -*-
"""G1/G2/item 42 回归：控制台面板不得盖住悬浮窗小窗，也不得越出屏幕。

为什么这条不变量值得单独测
--------------------------
"面板压住小窗"的症状是**用户点不到小窗，也就没法再拖它**——面板一盖，唯一
把窗口拖出来的手段就没了。旧版（Tk）在 1366 屏 + display_width=960 的组合下
恒相交（T-14 记录），因此这里按**几何不变量**测，而不是钉死某组坐标。

v2.1 落点变化（规则没变）
-------------------------
Tk 版把几何算在 `_position_top_right` 里，测试用假 root/假 panel 的
`geometry("WxH+X+Y")` 串断言。Qt 之后拆成两半：
- `OverlayWindow` 自己负责"贴右上角"（`position_top_right`）；
- `ViewerApp._panel_layout` 负责"面板该放哪"，是**纯几何计算**（输入
  float_left / 屏幕可用区 / 面板 sizeHint，输出 (x, y)），与窗口是否已创建无关。

因此本文件直接对 `_panel_layout` 断言：它比旧口径更强——旧版断言的是
"下发出去的 geometry 串"，现在断言的是"算出来的落点"，不需要伪造窗口树。

hermetic：`ViewerApp.__new__` + 假 panel（只提供 sizeHint）+ patch
`_panel_screen` / `_float_rect`，不建任何真实窗口。
"""
import unittest
from unittest import mock

import viewer


class _FakePanel:
    """只提供 `_panel_layout` 需要的 `sizeHint()`。"""

    def __init__(self, reqw=694, reqh=1010):
        self._reqw = reqw
        self._reqh = reqh

    def sizeHint(self):     # noqa: N802 - Qt 命名
        class _Size:
            def __init__(self, w, h):
                self._w = w
                self._h = h

            def width(self):
                return self._w

            def height(self):
                return self._h

        return _Size(self._reqw, self._reqh)


class _Rect:
    """模拟 QRect 的可用子集（`QGuiApplication` 在没有窗口时也拿不到真实屏幕）。"""

    def __init__(self, left, top, width, height):
        self._l, self._t, self._w, self._h = left, top, width, height

    def left(self):
        return self._l

    def top(self):
        return self._t

    def right(self):
        return self._l + self._w - 1

    def bottom(self):
        return self._t + self._h - 1


def _app(panel_reqw=694, panel_reqh=1010, screen_w=2560, screen_h=1440,
         float_rect=(2189, 10, 2550, 213)):
    """构造只含 `_panel_layout` 所需依赖的 ViewerApp。"""
    app = viewer.ViewerApp.__new__(viewer.ViewerApp)
    app.panel = _FakePanel(reqw=panel_reqw, reqh=panel_reqh)
    app._panel_screen = lambda: _Rect(0, 0, screen_w, screen_h)
    app._float_rect = lambda: float_rect
    return app


def _layout(app, float_left):
    return viewer.ViewerApp._panel_layout.__get__(app)(app.panel, float_left)


class TestPanelAvoidsFloat(unittest.TestCase):
    """核心不变量：横向放得下就贴左侧，放不下也不许压住小窗。"""

    def test_panel_sits_left_of_float_with_gap(self):
        """默认 361 宽小窗（left=2189）：面板右缘停在悬浮窗左侧 20px 处。"""
        app = _app()
        x, y = _layout(app, 2189)
        gap = viewer.ViewerApp._PANEL_GAP
        self.assertEqual(x + 694, 2189 - gap,
                         "面板右缘没停在悬浮窗左侧 gap 处（会压住小窗）")
        self.assertEqual(y, viewer.ViewerApp._PANEL_Y)

    def test_no_overlap_invariant(self):
        """不变量：面板矩形与悬浮窗矩形不相交（含历史失效组合）。

        参数组必须包含已知失效形态（1366 屏 + display_width=960、1080p@150%），
        否则等于没有回归保护。
        """
        combos = (
            (361, 694, 2560),      # 宽屏默认
            (960, 694, 2560),      # 宽屏 + 大窗
            (380, 500, 1920),      # 宽屏中等
            (160, 694, 1920),      # 宽屏小窗
            (960, 694, 1366),      # T-14：1366 屏 + 960 小窗（旧实现恒相交）
            (600, 694, 1280),      # 窄屏（收窄兜底）
            (361, 694, 1024),      # 小屏
        )
        for label_w, panel_w, screen_w in combos:
            with self.subTest(label_w=label_w, panel_w=panel_w, screen_w=screen_w):
                float_left = screen_w - label_w - 10
                app = _app(panel_reqw=panel_w, screen_w=screen_w,
                           float_rect=(float_left, 10, screen_w - 10, 213))
                x, y = _layout(app, float_left)
                px1, px2 = x, x + panel_w
                py1, py2 = y, y + 1010
                fx1, fx2 = float_left, screen_w - 10
                fy1, fy2 = 10, 213
                overlap = not (px2 <= fx1 or px1 >= fx2 or py2 <= fy1 or py1 >= fy2)
                self.assertFalse(
                    overlap,
                    "面板与悬浮窗相交（小窗被盖，用户点不到也就拖不动）："
                    "panel=(%d,%d,%d,%d) float=(%d,%d,%d,%d)"
                    % (px1, py1, px2, py2, fx1, fy1, fx2, fy2))
                self.assertGreaterEqual(x, 0, "面板左缘越出屏幕")

    def test_overlap_judgement_is_not_masked_by_shortcircuit(self):
        """负向对照：不相交判据必须真的能判出「相交」。

        构造必然相交的一对矩形，断言 overlap 为 True。若将来有人把某个判据项写成
        永远为真，短路会把相交判成不相交，本用例即变红——上面的不变量在多数组合
        下可能被第一项短路命中，单靠它区分不了"求值"与"短路"。
        """
        panel = (0, 600, 500, 1000)
        float_ = (450, 620, 900, 900)        # 纵向必然相交（[620,900] ⊂ [600,1000]）
        px1, py1, px2, py2 = panel
        fx1, fy1, fx2, fy2 = float_
        overlap = not (px2 <= fx1 or px1 >= fx2 or py2 <= fy1 or py1 >= fy2)
        self.assertTrue(overlap, "不相交判据把必然相交的矩形判成了不相交")
        # 只改横向一项：横向分离时不得报相交
        px1, px2 = 0, 400
        overlap = not (px2 <= fx1 or px1 >= fx2 or py2 <= fy1 or py1 >= fy2)
        self.assertFalse(overlap, "横向已分离却判成相交")

    def test_panel_missing_no_crash(self):
        """构建顺序：`_build_ui` 里定位先于 `_build_panel` 跑，面板还不存在。"""
        app = _app()
        app.panel = None
        self.assertEqual(_layout(app, 2189), (None, None))


class TestPanelNarrowScreen(unittest.TestCase):
    """T-14/G1/G2：窄屏与短屏的兜底（贴左缘 / 纵向下移 / y 钳制）。"""

    def test_narrow_screen_panel_pinned_to_screen_left(self):
        """1366 屏 + 960 小窗：横向放不下 → 面板贴屏幕左缘（x=0）。"""
        app = _app(panel_reqw=694, screen_w=1366,
                   float_rect=(1366 - 960 - 10, 10, 1356, 213))
        x, _y = _layout(app, 1366 - 960 - 10)
        self.assertEqual(x, 0, "窄屏没有贴左缘（会越出屏幕）")

    def test_no_negative_coords(self):
        """任何组合都不得产生负坐标（越界位置会被窗口管理器原样保留）。"""
        for panel_w, screen_w in ((694, 1366), (900, 1024)):
            with self.subTest(screen_w=screen_w):
                float_left = screen_w - 700 - 10
                app = _app(panel_reqw=panel_w, screen_w=screen_w,
                           float_rect=(float_left, 10, screen_w - 10, 213))
                x, y = _layout(app, float_left)
                self.assertGreaterEqual(x, 0)
                self.assertGreaterEqual(y, 0)

    def test_dropped_below_float_when_no_horizontal_room(self):
        """小窗几乎占满屏宽 → 纵向躲到小窗下方（否则面板压住小窗）。"""
        app = _app(panel_reqw=694, screen_w=1024, screen_h=1400,
                   float_rect=(0, 10, 1014, 213))
        x, y = _layout(app, 24)
        self.assertEqual(x, 0)
        self.assertEqual(y, 213 + viewer.ViewerApp._PANEL_GAP,
                         "横向放不下时没有纵向避开小窗")

    def test_panel_y_clamped_on_short_screen(self):
        """屏高不够 + 高面板：y 钳进屏内（面板比屏高时只能贴顶，尽力而为）。"""
        app = _app(panel_reqh=1010, screen_h=800)
        _x, y = _layout(app, 2189)
        self.assertEqual(y, viewer.ViewerApp._PANEL_MARGIN)

    def test_panel_y_raised_when_footer_would_overflow(self):
        """屏高 1080 + 面板高 1050：y 上抬到"底部刚好留 margin"，footer 完整可见。

        注意 QRect 的 `bottom()` 是 `top + height - 1`（与 Tk 的 `screenheight` 差一），
        因此期望值是 `bottom - reqh - margin + 1`，不是 `screen_h - reqh - margin`。
        这一处差一在真实 QRect 下是对的；用桩模拟时必须照 QRect 语义写，
        否则测的是桩的行为而不是代码的行为。
        """
        app = _app(panel_reqh=1050, screen_h=1080)
        _x, y = _layout(app, 2189)
        self.assertEqual(y, 19)
        self.assertLessEqual(y + 1050 - 1, 1080 - 1 - viewer.ViewerApp._PANEL_MARGIN,
                             "面板底缘越过了屏底留白（footer 按钮会被裁掉）")


class TestPanelFollowsFloat(unittest.TestCase):
    """item 42 / ui-035：面板必须跟着悬浮窗左缘走。"""

    def _positioned_app(self, float_left=2189, panel_w=694):
        app = viewer.ViewerApp.__new__(viewer.ViewerApp)
        app.panel = mock.MagicMock()
        app.panel.sizeHint.return_value.width.return_value = panel_w
        app.panel.sizeHint.return_value.height.return_value = 1010
        app.panel.x.return_value = -9999
        app.panel.y.return_value = -9999
        app._panel_screen = lambda: _Rect(0, 0, 2560, 1440)
        app._float_rect = lambda: (float_left, 10, 2550, 213)
        app._float_left = float_left
        app._panel_auto_xy = None
        app._panel_user_moved = False
        return app

    def test_panel_uses_float_left(self):
        """`_position_panel_left_of` 用悬浮窗**实际**左缘，不用屏幕右缘推算。"""
        app = self._positioned_app()
        viewer.ViewerApp._position_panel_left_of.__get__(app)(2189)
        x, y = app.panel.move.call_args.args[:2]
        self.assertEqual(x + 694, 2189 - viewer.ViewerApp._PANEL_GAP)
        self.assertEqual(y, viewer.ViewerApp._PANEL_Y)

    def test_float_resize_moves_panel_again(self):
        """滑块放大悬浮窗后重新让位（否则面板又压上来）。"""
        app = self._positioned_app()
        viewer.ViewerApp._position_panel_left_of.__get__(app)(2189)
        first = app.panel.move.call_args.args[:2]
        # 悬浮窗变宽：左缘左移到 1590
        app._float_rect = lambda: (1590, 10, 2550, 213)
        app.panel.x.return_value = -9999
        app.panel.y.return_value = -9999
        viewer.ViewerApp._position_panel_left_of.__get__(app)(1590)
        second = app.panel.move.call_args.args[:2]
        self.assertNotEqual(first, second, "悬浮窗变宽后面板没有重新让位")

    def test_geom_unchanged_skips_move(self):
        """ui-042：位置一致时跳过 move()（状态文本一变就走本函数，多余移动会掉帧）。"""
        app = self._positioned_app()
        viewer.ViewerApp._position_panel_left_of.__get__(app)(2189)
        x, y = app.panel.move.call_args.args[:2]
        app.panel.move.reset_mock()
        # 面板已在该位置
        app.panel.x.return_value = x
        app.panel.y.return_value = y
        viewer.ViewerApp._position_panel_left_of.__get__(app)(2189)
        app.panel.move.assert_not_called()

    def test_user_moved_panel_not_touched(self):
        """用户手动拖过面板（位置与上次自动定位不符）→ 不再自动挪动。"""
        app = self._positioned_app()
        viewer.ViewerApp._position_panel_left_of.__get__(app)(2189)
        # 用户拖到 (300, 400)：与 _panel_auto_xy 不符
        app.panel.x.return_value = 300
        app.panel.y.return_value = 400
        app.panel.move.reset_mock()
        viewer.ViewerApp._position_panel_left_of.__get__(app)(2189)
        self.assertTrue(app._panel_user_moved)
        app.panel.move.assert_not_called()

    def test_no_float_left_no_move(self):
        """悬浮窗尚未定位（左缘未知）→ 本轮不动面板（避免先跳到错位置再跳回来）。"""
        app = self._positioned_app()
        app._float_left = None
        viewer.ViewerApp._position_panel_left_of.__get__(app)(None)
        app.panel.move.assert_not_called()


class TestPanelLayoutSource(unittest.TestCase):
    """源码守卫：不变量不能只活在测试夹具里。"""

    def test_layout_has_vertical_fallback(self):
        """迁移时一度只剩"贴屏幕左缘"——窄屏下面板会盖住小窗，必须保留纵向兜底。"""
        import inspect
        src = inspect.getsource(viewer.ViewerApp._panel_layout)
        self.assertIn("_float_rect", src, "_panel_layout 没读悬浮窗矩形，无法纵向避开")
        self.assertIn("below", src, "_panel_layout 缺少纵向下移兜底")

    def test_panel_position_uses_gap_constant(self):
        import inspect
        src = inspect.getsource(viewer.ViewerApp._panel_layout)
        self.assertIn("_PANEL_GAP", src, "面板与悬浮窗之间的间隙没有用统一常量")


if __name__ == "__main__":
    unittest.main()
