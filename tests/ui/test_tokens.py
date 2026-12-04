# -*- coding: utf-8 -*-
"""设计令牌 WCAG 对比度与主题 QSS 生成锁定测试。"""

import re
import unittest

from cooppeek.ui import tokens as T
from cooppeek.ui.theme import build_qss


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

    def test_parse_hex_and_rgba_validation(self) -> None:
        self.assertEqual(T.parse_hex("#102030"), (16, 32, 48))
        self.assertEqual(T.rgba("#102030", 0.5), "rgba(16, 32, 48, 0.5)")
        with self.assertRaises(ValueError):
            T.parse_hex("#123")
        with self.assertRaises(ValueError):
            T.rgba("#102030", 1.5)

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
        self.assertTrue(used_hexes.issubset(token_hexes), "QSS 中存在未入 tokens 的游离色值: %s" % (used_hexes - token_hexes))


if __name__ == "__main__":
    unittest.main()
