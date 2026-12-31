# -*- coding: utf-8 -*-
"""设计令牌 WCAG 对比度与主题 QSS 生成锁定测试。"""

import re
import sys
import unittest

from PySide6.QtGui import QPalette

from cooppeek.ui import tokens as T
from cooppeek.ui.theme import build_palette, build_qss


class TestTokensAndTheme(unittest.TestCase):
    def test_contrast_requirements_met_on_card_bg(self) -> None:
        for name, minimum in T.CONTRAST_REQUIREMENTS.items():
            color = getattr(T, name)
            ratio = T.ui_contrast_ratio(color, T.CONTRAST_BG)
            self.assertGreaterEqual(
                ratio,
                minimum,
                "%s (%s) 对 %s 对比度 %.2f < %.2f" % (name, color, T.CONTRAST_BG, ratio, minimum),
            )

    def test_fg_tertiary_meets_wcag_aa_across_surfaces_and_hierarchy(self) -> None:
        for bg_name in ("BG_BASE", "BG_RAISED", "ACCENT_MUTED", "BG_HOVER"):
            bg = getattr(T, bg_name)
            ratio = T.ui_contrast_ratio(T.FG_TERTIARY, bg)
            self.assertGreaterEqual(
                ratio,
                4.5,
                "FG_TERTIARY (%s) 对 %s (%s) 对比度 %.2f < 4.50"
                % (T.FG_TERTIARY, bg_name, bg, ratio),
            )
        self.assertLess(
            T.relative_luminance(T.FG_TERTIARY),
            T.relative_luminance(T.FG_SECONDARY),
            "FG_TERTIARY (%s) 相对亮度应低于 FG_SECONDARY (%s)" % (T.FG_TERTIARY, T.FG_SECONDARY),
        )

    def test_status_colors_within_balanced_contrast_range(self) -> None:
        lo, hi = T.STATUS_CONTRAST_RANGE
        for name in ("STATUS_ONLINE", "STATUS_BUSY", "STATUS_ERROR", "STATUS_OFFLINE"):
            color = getattr(T, name)
            ratio = T.ui_contrast_ratio(color, T.CONTRAST_BG)
            self.assertGreaterEqual(ratio, lo, "%s 对比度 %.2f < %.2f" % (name, ratio, lo))
            self.assertLessEqual(ratio, hi, "%s 对比度 %.2f > %.2f" % (name, ratio, hi))

    def test_white_text_readable_on_all_accent_fills(self) -> None:
        for name in ("ACCENT", "ACCENT_HOVER", "ACCENT_PRESSED"):
            ratio = T.ui_contrast_ratio(T.FG_ON_ACCENT, getattr(T, name))
            self.assertGreaterEqual(ratio, 4.5, "FG_ON_ACCENT on %s: %.2f < 4.5" % (name, ratio))

    def test_parse_hex_validation(self) -> None:
        self.assertEqual(T.parse_hex("#102030"), (16, 32, 48))
        with self.assertRaises(ValueError):
            T.parse_hex("#123")

    def test_build_qss_contains_only_token_colors_and_valid_braces(self) -> None:
        qss = build_qss()
        self.assertIn(T.BG_BASE, qss)
        self.assertIn(T.ACCENT, qss)
        self.assertEqual(qss.count("{"), qss.count("}"))
        # 所有十六进制色值必须来源于 tokens 模块
        token_hexes = {
            v.upper()
            for v in vars(T).values()
            if isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v)
        }
        used_hexes = {m.upper() for m in re.findall(r"#[0-9a-fA-F]{6}", qss)}
        self.assertTrue(
            used_hexes.issubset(token_hexes),
            "QSS 中存在未入 tokens 的游离色值: %s" % (used_hexes - token_hexes),
        )

    def test_focus_tokens_meet_wcag_non_text_contrast(self) -> None:
        self.assertGreaterEqual(T.FOCUS_RING_WIDTH, 2)
        self.assertGreaterEqual(T.FOCUS_CONTRAST_MIN, 3.0)

        for bg_name in (
            "BG_DEEP",
            "BG_SIDEBAR",
            "BG_BASE",
            "BG_RAISED",
            "BG_HOVER",
            "BG_INPUT",
            "ACCENT_MUTED",
        ):
            ratio = T.ui_contrast_ratio(T.FOCUS_RING_COLOR, getattr(T, bg_name))
            self.assertGreaterEqual(
                ratio,
                T.FOCUS_CONTRAST_MIN,
                "FOCUS_RING_COLOR on %s 对比度 %.2f < %.2f"
                % (bg_name, ratio, T.FOCUS_CONTRAST_MIN),
            )

        for fill_name in (
            "ACCENT",
            "ACCENT_HOVER",
            "ACCENT_PRESSED",
            "DANGER",
            "DANGER_HOVER",
            "DANGER_PRESSED",
            "BG_DEEP",
            "BG_BASE",
            "BG_RAISED",
            "BG_HOVER",
        ):
            ratio = T.ui_contrast_ratio(T.FOCUS_RING_ON_FILL, getattr(T, fill_name))
            self.assertGreaterEqual(
                ratio,
                T.FOCUS_CONTRAST_MIN,
                "FOCUS_RING_ON_FILL on %s 对比度 %.2f < %.2f"
                % (fill_name, ratio, T.FOCUS_CONTRAST_MIN),
            )

    def test_qss_covers_focus_for_all_interactive_widgets_and_forbids_outline_none(self) -> None:
        qss = build_qss()
        self.assertIsNone(
            re.search(r"outline\s*:\s*none", qss, flags=re.IGNORECASE),
            "QSS 不得使用 outline: none（违反 WCAG 2.2 Failure F78）",
        )

        required_selectors = (
            "QPushButton:focus",
            'QPushButton[variant="primary"]:focus',
            'QPushButton[variant="danger"]:focus',
            'QPushButton[variant="ghost"]:focus',
            'QPushButton[variant="row-action"]:focus',
            'QPushButton[variant="overlay-quick"]:focus',
            'QPushButton[variant="pill"]:checked',
            'QPushButton[variant="pill"]:focus',
            'QPushButton[variant="pill"]:checked:focus',
            'QPushButton[variant="nav"]:checked',
            'QPushButton[variant="nav"]:focus',
            'QPushButton[variant="nav"]:checked:focus',
            'QPushButton[variant="rail-icon"]:checked',
            'QPushButton[variant="rail-icon"]:focus',
            'QPushButton[variant="rail-icon"]:checked:focus',
            "QCheckBox::indicator:focus",
            "QCheckBox::indicator:checked:focus",
            "QSlider::handle:horizontal:focus",
            "QTabBar::tab:focus",
            "QTabBar::tab:selected:focus",
            "QListWidget:focus",
            'QFrame[role="row"]:focus',
            'QAbstractButton[role="row"]:focus',
            "QComboBox QAbstractItemView:focus",
            "QLineEdit:focus",
            "QSpinBox:focus",
            "QDoubleSpinBox:focus",
            "QComboBox:focus",
            "QPlainTextEdit:focus",
        )
        for selector in required_selectors:
            self.assertIn(selector, qss, "QSS 缺少焦点选择器: %s" % selector)

        filled_focus_match = re.search(
            r'QPushButton\[variant="primary"\]:focus,\s*QPushButton\[variant="danger"\]:focus\s*\{([^}]*)\}',
            qss,
        )
        self.assertIsNotNone(filled_focus_match, "未找到 primary/danger 按钮独立 :focus 规则块")
        assert filled_focus_match is not None
        block = filled_focus_match.group(1)
        self.assertIn(T.FOCUS_RING_ON_FILL, block)
        self.assertNotIn(T.BORDER_FOCUS, block)

    def test_min_target_size_token_and_qss_rules_meet_wcag_258(self) -> None:
        self.assertGreaterEqual(T.MIN_TARGET_SIZE, 24)
        qss = build_qss()
        px = f"{T.MIN_TARGET_SIZE}px"

        def _rule_block(selector: str) -> str:
            m = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", qss)
            self.assertIsNotNone(m, "QSS 缺少规则块: %s" % selector)
            assert m is not None
            return m.group(1)

        for sel in (
            "QPushButton",
            'QPushButton[variant="ghost"]',
            'QPushButton[variant="row-action"]',
            'QPushButton[variant="overlay-quick"]',
        ):
            block = _rule_block(sel)
            self.assertIn(f"min-width: {px};", block, "%s 缺少 min-width: %s" % (sel, px))
            self.assertIn(f"min-height: {px};", block, "%s 缺少 min-height: %s" % (sel, px))

        chk_block = _rule_block("QCheckBox")
        self.assertIn(f"min-height: {px};", chk_block)

        ind_block = _rule_block("QCheckBox::indicator")
        ind_w = re.search(r"width:\s*(\d+)px;", ind_block)
        ind_h = re.search(r"height:\s*(\d+)px;", ind_block)
        self.assertIsNotNone(ind_w)
        self.assertIsNotNone(ind_h)
        assert ind_w is not None and ind_h is not None
        self.assertGreaterEqual(int(ind_w.group(1)), 18)
        self.assertGreaterEqual(int(ind_h.group(1)), 18)

        slider_block = _rule_block("QSlider:horizontal")
        self.assertIn(f"min-height: {px};", slider_block)

        handle_block = _rule_block("QSlider::handle:horizontal")
        hw = re.search(r"width:\s*(\d+)px;", handle_block)
        hh = re.search(r"height:\s*(\d+)px;", handle_block)
        hb = re.search(r"border:\s*(\d+)px\s+solid", handle_block)
        hr = re.search(r"border-radius:\s*(\d+)px;", handle_block)
        self.assertIsNotNone(hw)
        self.assertIsNotNone(hh)
        self.assertIsNotNone(hb)
        self.assertIsNotNone(hr)
        assert hw is not None and hh is not None and hb is not None and hr is not None
        # 20px 内容 + 两侧 2px 边框 = 24px 总命中区
        self.assertGreaterEqual(int(hw.group(1)) + 2 * int(hb.group(1)), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(int(hh.group(1)) + 2 * int(hb.group(1)), T.MIN_TARGET_SIZE)
        self.assertGreaterEqual(int(hr.group(1)), 12)

    def test_non_text_contrast_requirements_met(self) -> None:
        self.assertEqual(T.BORDER_INPUT, "#6B738C")
        self.assertEqual(T.BORDER_CONTROL, "#6B738C")
        self.assertEqual(T.BORDER_CONTROL_HOVER, "#757D99")
        self.assertEqual(T.BORDER_SUBTLE, "#252938")
        self.assertEqual(T.BORDER_FOCUS, "#7C6AF2")

        for token_name in (
            "BORDER_INPUT",
            "BORDER_CONTROL",
            "BORDER_CONTROL_HOVER",
            "BORDER_FOCUS",
        ):
            self.assertIn(token_name, T.NON_TEXT_CONTRAST_REQUIREMENTS)

        for token_name, (surfaces, minimum) in T.NON_TEXT_CONTRAST_REQUIREMENTS.items():
            self.assertGreaterEqual(minimum, 3.0)
            color = getattr(T, token_name)
            for surface_name in surfaces:
                surface = getattr(T, surface_name)
                ratio = T.ui_contrast_ratio(color, surface)
                self.assertGreaterEqual(
                    ratio,
                    minimum,
                    "%s (%s) 对 %s (%s) 对比度 %.2f < %.2f"
                    % (token_name, color, surface_name, surface, ratio, minimum),
                )

    def test_interactive_and_decorative_border_token_separation(self) -> None:
        qss = build_qss()

        def _rule_block(selector: str) -> str:
            m = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", qss)
            self.assertIsNotNone(m, "QSS 缺少规则块: %s" % selector)
            assert m is not None
            return m.group(1)

        # 交互控件边界必须使用高对比度 BORDER_CONTROL
        for sel in (
            "QPushButton",
            'QPushButton[variant="pill"]',
            'QPushButton[variant="rail-icon"]',
            "QTabBar::tab",
        ):
            block = _rule_block(sel)
            self.assertIn(T.BORDER_CONTROL, block, "%s 应使用 BORDER_CONTROL" % sel)
            self.assertNotIn(T.BORDER_SUBTLE, block, "%s 不应使用 BORDER_SUBTLE" % sel)

        # 悬停态按钮（BG_ACTIVE 底色）必须使用 BORDER_CONTROL_HOVER
        for sel in (
            "QPushButton:hover",
            'QPushButton[variant="overlay-quick"]:hover',
        ):
            block = _rule_block(sel)
            self.assertIn(T.BORDER_CONTROL_HOVER, block, "%s 应使用 BORDER_CONTROL_HOVER" % sel)

        # 装饰性容器继续保留低对比度 BORDER_SUBTLE
        for sel in (
            'QFrame[role="card"]',
            'QFrame[role="empty-card"]',
            "QTabWidget::pane",
        ):
            block = _rule_block(sel)
            self.assertIn(T.BORDER_SUBTLE, block, "%s 应保留 BORDER_SUBTLE" % sel)

    def test_dark_palette_and_placeholder_contrast_meet_wcag_aa(self) -> None:
        pal = build_palette()
        self.assertEqual(
            pal.color(QPalette.ColorGroup.Active, QPalette.ColorRole.PlaceholderText)
            .name()
            .upper(),
            T.FG_TERTIARY.upper(),
        )
        self.assertEqual(
            pal.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.PlaceholderText)
            .name()
            .upper(),
            T.FG_DISABLED.upper(),
        )
        self.assertEqual(
            pal.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Window).name().upper(),
            T.BG_BASE.upper(),
        )
        self.assertEqual(
            pal.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Base).name().upper(),
            T.BG_INPUT.upper(),
        )
        self.assertGreaterEqual(T.ui_contrast_ratio(T.FG_TERTIARY, T.BG_INPUT), 6.12)

        qss = build_qss()
        self.assertIn(f"placeholder-text-color: {T.FG_TERTIARY};", qss)
        self.assertNotIn("PySide6.QtSvg", sys.modules)

    def test_slider_focus_contrast_and_scrollbar_spinbox_24px_targets(self) -> None:
        qss = build_qss()
        px = f"{T.MIN_TARGET_SIZE}px"

        def _rule_block(selector: str) -> str:
            m = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", qss)
            self.assertIsNotNone(m, "QSS 缺少规则块: %s" % selector)
            assert m is not None
            return m.group(1)

        slider_focus = _rule_block("QSlider::handle:horizontal:focus")
        self.assertIn(f"background-color: {T.ACCENT};", slider_focus)
        self.assertIn(T.FOCUS_RING_ON_FILL, slider_focus)
        self.assertGreaterEqual(T.ui_contrast_ratio(T.ACCENT, T.FG_PRIMARY), 3.0)
        self.assertGreaterEqual(T.ui_contrast_ratio(T.FOCUS_RING_ON_FILL, T.ACCENT), 3.0)

        vbar = _rule_block("QScrollBar:vertical")
        self.assertIn(f"width: {px};", vbar)
        vhandle = _rule_block("QScrollBar::handle:vertical")
        self.assertIn(f"min-height: {px};", vhandle)

        hbar = _rule_block("QScrollBar:horizontal")
        self.assertIn(f"height: {px};", hbar)
        hhandle = _rule_block("QScrollBar::handle:horizontal")
        self.assertIn(f"min-width: {px};", hhandle)

        for sel in (
            "QSpinBox::up-button, QDoubleSpinBox::up-button",
            "QSpinBox::down-button, QDoubleSpinBox::down-button",
        ):
            block = _rule_block(sel)
            self.assertIn(f"width: {px};", block)
            self.assertIn(f"height: {px};", block)

    def test_overlay_quick_checked_qss_rules_and_focus_order(self) -> None:
        qss = build_qss()

        def _rule_block(selector: str) -> str:
            m = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", qss)
            self.assertIsNotNone(m, "QSS 缺少规则块: %s" % selector)
            assert m is not None
            return m.group(1)

        checked_sel = 'QPushButton[variant="overlay-quick"]:checked'
        checked_hover_sel = 'QPushButton[variant="overlay-quick"]:checked:hover'
        focus_sel = 'QPushButton[variant="overlay-quick"]:focus'

        for sel in (checked_sel, checked_hover_sel):
            block = _rule_block(sel)
            self.assertIn(f"background-color: {T.ACCENT_MUTED};", block)
            self.assertIn(f"color: {T.ACCENT_TEXT};", block)
            self.assertIn(f"border: 1px solid {T.BORDER_FOCUS};", block)
            self.assertIn("font-weight: 600;", block)

        # :checked 必须在 :focus 之前，确保勾选按钮获得焦点时 2px 焦点环不被覆盖
        checked_pos = qss.index(f"{checked_sel} {{")
        focus_pos = qss.index(f"{focus_sel} {{")
        self.assertLess(checked_pos, focus_pos)
        self.assertGreaterEqual(T.ui_contrast_ratio(T.BORDER_FOCUS, T.BG_DEEP), 3.0)
        self.assertGreaterEqual(T.ui_contrast_ratio(T.ACCENT_TEXT, T.ACCENT_MUTED), 4.5)


if __name__ == "__main__":
    unittest.main()
