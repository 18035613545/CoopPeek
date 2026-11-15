# -*- coding: utf-8 -*-
"""设计令牌与主题的契约测试（纯计算 + offscreen，CI 可跑）。

锁三件事：
  1. 令牌值本身（防止"改主题色顺手调低了可读性"）；
  2. 全部前景色/背景组合的对比度达标（WCAG 相对亮度口径）；
  3. `build_qss` 的输出里**不出现 tokens 之外的色值字面量**——这条是
     `ui/theme.py` 顶部写下的硬约束，不测它等于没约束。

为什么不依赖真实屏幕：`QT_QPA_PLATFORM=offscreen` 下 QApplication 可创建，
字体枚举会返回空列表（本机实测 0 族），因此涉及**字体族存在性**的断言一律
不写死族名，只断言"解析函数在没有可用族时返回空串、不抛异常"。
"""
import os
import re
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import ui.tokens as T  # noqa: E402  (必须先设 QT_QPA_PLATFORM)


def _ensure_app():
    """创建（或复用）QApplication。

    必须在任何 `QFontDatabase` / `QFont` 之前调用：Qt 在**没有** QGuiApplication
    时访问 QFontDatabase 不是抛 Python 异常，而是直接让进程死掉（本机实测退出码
    0xC0000409，Windows 上表现为"测试跑到一半无声消失"）。用 `instance()` 保证
    全测试只建一个实例——Qt 不允许建第二个，重复创建会崩在 C++ 层。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestTokenValues(unittest.TestCase):
    """令牌取值本身。刻意写死数值：这些值是被对比度算式反推出来的，不是审美。"""

    def test_background_layers_are_ordered(self):
        """背景层级必须从深到浅：DEEP < BASE < RAISED < HOVER（看代码时能靠明度判断层级）。"""
        order = [T.BG_DEEP, T.BG_BASE, T.BG_RAISED, T.BG_HOVER]
        lum = [T.relative_luminance(c) for c in order]
        self.assertEqual(lum, sorted(lum),
                         "背景层级明度未递增：%r -> %r" % (order, lum))

    def test_accent_states_darken_not_brighten(self):
        """强调色的 hover/pressed 必须比常态**更深**。

        这条反直觉但必要：白字压在原强调色上对比度是 5.68，若 hover 调亮，
        白字立刻掉到 4.03（不达标）。所以"按下去变亮"在这种前景配置下是错的。
        """
        base = T.relative_luminance(T.ACCENT)
        self.assertLess(T.relative_luminance(T.ACCENT_HOVER), base,
                        "ACCENT_HOVER 比 ACCENT 亮：白色前景对比度会跌破 4.5")
        self.assertLess(T.relative_luminance(T.ACCENT_PRESSED),
                        T.relative_luminance(T.ACCENT_HOVER),
                        "ACCENT_PRESSED 应比 ACCENT_HOVER 更深")

    def test_status_colors_within_contrast_band(self):
        """状态色既要可读，也不能刺眼——上下界都锁。

        只锁下界会诱导"越亮越安全"，最终得到一组塑料感很强的状态色。
        """
        low, high = T.STATUS_CONTRAST_RANGE
        for name in ("STATUS_ONLINE", "STATUS_BUSY", "STATUS_ERROR", "STATUS_OFFLINE"):
            color = getattr(T, name)
            ratio = T.ui_contrast_ratio(color, T.CONTRAST_BG)
            self.assertGreaterEqual(ratio, low, "%s 对比度 %.2f 低于 %.1f" % (name, ratio, low))
            self.assertLessEqual(ratio, high, "%s 对比度 %.2f 高于 %.1f" % (name, ratio, high))


class TestContrastRequirements(unittest.TestCase):
    """`CONTRAST_REQUIREMENTS` 里列出的每一对都必须达标（表驱动，新增前景色自动纳入）。"""

    def test_every_requirement_passes(self):
        for token_name, minimum in T.CONTRAST_REQUIREMENTS.items():
            color = getattr(T, token_name)
            ratio = T.ui_contrast_ratio(color, T.CONTRAST_BG)
            self.assertGreaterEqual(
                ratio, minimum,
                "%s=%s 在 %s 上对比度 %.2f < 要求 %.1f"
                % (token_name, color, T.CONTRAST_BG, ratio, minimum))

    def test_on_accent_text_passes_on_every_accent_state(self):
        """强调色按钮上的白字，在常态/hover/pressed 三种底色下都要达标。

        这是最容易漏的一处：只测常态会放过"hover 变亮导致白字不可读"。
        """
        for bg_name in ("ACCENT", "ACCENT_HOVER", "ACCENT_PRESSED"):
            ratio = T.ui_contrast_ratio(T.FG_ON_ACCENT, getattr(T, bg_name))
            self.assertGreaterEqual(ratio, 4.5,
                                    "白字在 %s 上仅 %.2f" % (bg_name, ratio))

    def test_disabled_text_is_intentionally_below_threshold(self):
        """禁用态是**故意**低对比度的（看起来就该点不动），别被"全部达标"误伤去调亮。"""
        ratio = T.ui_contrast_ratio(T.FG_DISABLED, T.CONTRAST_BG)
        self.assertLess(ratio, 4.5,
                        "FG_DISABLED 对比度 %.2f 已达标：禁用态会看不出禁用" % ratio)


class TestColorHelpers(unittest.TestCase):
    """`parse_hex` / `rgba` / 对比度算式的边界行为。"""

    def test_parse_hex_formats(self):
        self.assertEqual(T.parse_hex("#FF0000"), (255, 0, 0))
        self.assertEqual(T.parse_hex("#ff0000"), (255, 0, 0))

    def test_parse_hex_rejects_garbage(self):
        """只接受 6 位 `#RRGGBB`。

        3 位简写 `#fff` **有意不支持**：tokens 是配色唯一来源，简写会让人以为
        "顺手写个 #fff 也行"，进而把非令牌色值混进 QSS（`test_no_unexpected_hex_literals`
        想守的就是这条）。宁可在这里抛错。
        """
        for bad in ("", "red", "#12345", "#gggggg", "#fff", None):
            with self.assertRaises((ValueError, TypeError)):
                T.parse_hex(bad)

    def test_rgba_output_is_qt_style(self):
        out = T.rgba("#6E5AE6", 0.5)
        self.assertTrue(out.startswith("rgba("), out)
        self.assertIn("0.5", out)

    def test_contrast_ratio_bounds(self):
        """同色对比度应为 1.0，黑白应为 21.0（WCAG 定义的两个端点）。"""
        self.assertAlmostEqual(T.ui_contrast_ratio("#123456", "#123456"), 1.0, places=2)
        self.assertAlmostEqual(T.ui_contrast_ratio("#FFFFFF", "#000000"), 21.0, places=2)


class TestBuildQss(unittest.TestCase):
    """QSS 拼装：不引入新色值字面量，且必须覆盖关键部件。"""

    @classmethod
    def setUpClass(cls):
        _ensure_app()
        import ui.theme as theme
        cls.qss = theme.build_qss("Test Family")

    def test_no_unexpected_hex_literals(self):
        """QSS 里出现的每个 hex 色都必须来自 tokens。

        这条是 `ui/theme.py` 的设计约束之一：允许在拼装函数里写字符串，
        不允许写**新的颜色**，否则"改一个主题色要翻 20 处"的老问题会从 Tk 搬过来。
        """
        allowed = {getattr(T, n).lower() for n in dir(T)
                   if n.isupper() and isinstance(getattr(T, n), str)
                   and re.match(r"^#[0-9a-fA-F]{6}$", getattr(T, n))}
        found = {m.group(0).lower() for m in re.finditer(r"#[0-9a-fA-F]{6}\b", self.qss)}
        stray = found - allowed
        self.assertEqual(stray, set(), "QSS 里出现 tokens 之外的颜色：%s" % sorted(stray))

    def test_关键部件都有样式(self):
        for sel in ("QPushButton", "QLineEdit", "QScrollBar::handle:vertical",
                    "QSlider::groove:horizontal", "QMenu::item", "QToolTip"):
            self.assertIn(sel, self.qss, "QSS 缺少 %s 的样式（会退回平台默认浅色）" % sel)

    def test_family_is_injected_when_given(self):
        self.assertIn("Test Family", self.qss)

    def test_family_omitted_when_empty(self):
        """族名为空时不得写出 `font-family: ''`——那会让 Qt 找不到字体而回退衬线。"""
        import ui.theme as theme
        qss = theme.build_qss("")
        self.assertNotIn("font-family: ''", qss)

    def test_输入框必须带边框(self):
        """输入框不能只靠底色层级区分（深色主题下会"消失"）。

        实测背景：`BG_INPUT(#0F0F14)` 与卡片底 `BG_RAISED(#1A1A21)` 的对比度只有
        1.1:1，`border: none` 时共享端「传输/采集」两页的监听地址、fps、JPEG 质量、
        缩放系数与右侧纯文本标签完全混在一起，用户分不清哪些字段可编辑。
        同一份 QSS 里 `QCheckBox::indicator` 带了 1px 边框，所以复选框一眼可见、
        输入框反而看不见——这个对照本身就是缺陷证据。

        这条锁的是"存在可见描边"，不是具体色值：色值换了不算回归，改回
        `border: none` 才算。
        """
        m = re.search(
            r"QLineEdit,\s*QSpinBox,\s*QDoubleSpinBox,\s*QComboBox\s*\{(.*?)\}",
            self.qss, re.S)
        self.assertIsNotNone(m, "QSS 里找不到输入框的样式块")
        block = m.group(1)
        self.assertNotIn("border: none", block,
                         "输入框不得无边框：深色主题下会与卡片底融为一体")
        self.assertRegex(block, r"border:\s*1px\s+solid\s+#[0-9a-fA-F]{6}",
                         "输入框缺少 1px 实线描边")


class TestFontResolution(unittest.TestCase):
    """字体解析的降级行为（不写死族名：offscreen 下枚举为空）。"""

    def test_resolve_family_returns_empty_or_known(self):
        _ensure_app()
        import ui.theme as theme
        got = theme.resolve_family(T.FONT_FAMILIES)
        self.assertIsInstance(got, str)
        if got:
            self.assertIn(got, T.FONT_FAMILIES, "返回了候选链之外的族名")

    def test_resolve_family_empty_candidates(self):
        _ensure_app()
        import ui.theme as theme
        self.assertEqual(theme.resolve_family(()), "")


if __name__ == "__main__":
    unittest.main()
