# -*- coding: utf-8 -*-
"""OverlayWindow 与 VideoCanvas 零分配复用缓冲、非对齐宽度像素正确性及 ui-043 限高测试。"""

import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication

from cooppeek.ui.overlay import OverlayWindow


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


class TestOverlayWindow(unittest.TestCase):
    def test_non_aligned_width_and_non_contiguous_view_pixel_accuracy(self) -> None:
        ov = OverlayWindow("等待")
        self.addCleanup(ov.close)
        # 854*3 = 2562 不是 4 字节对齐，再叠一个带行步长填充的非 C 连续视图
        padded = np.zeros((120, 864, 3), dtype=np.uint8)
        view = padded[:, :854, :]
        self.assertFalse(view.flags.c_contiguous)
        # 左上与右下写入独特 BGR 值：BGR=(10, 120, 240)
        view[0, 0] = (10, 120, 240)
        view[119, 853] = (200, 50, 30)

        self.assertTrue(ov.show_frame(view))
        self.assertTrue(ov.has_frame)
        img1 = ov.canvas.current_image()
        self.assertIsNotNone(img1)
        assert img1 is not None
        self.assertEqual((img1.width(), img1.height()), (854, 120))
        c0 = img1.pixelColor(0, 0)
        self.assertEqual((c0.red(), c0.green(), c0.blue()), (240, 120, 10))
        c1 = img1.pixelColor(853, 119)
        self.assertEqual((c1.red(), c1.green(), c1.blue()), (30, 50, 200))

        # 同尺寸第二帧必须原地复用同一个 QImage 对象（零堆分配抖动）
        self.assertTrue(ov.show_frame(view))
        img2 = ov.canvas.current_image()
        self.assertIs(img1, img2)

    def test_ui043_convergent_total_height_cap_on_extreme_portrait(self) -> None:
        ov = OverlayWindow("竖屏测试")
        self.addCleanup(ov.close)
        ov.set_display_width(480)
        # 模拟 1280x720 屏幕：float_max_height = 720 - 80 = 640
        fake_geo = QRect(0, 0, 1280, 720)
        portrait = np.zeros((2000, 100, 3), dtype=np.uint8)
        with patch.object(ov, "_screen_geometry", return_value=fake_geo):
            self.assertTrue(ov.show_frame(portrait))
            self.assertLessEqual(ov.height(), ov.float_max_height())

    def test_show_text_invalidates_position_cache_and_clears_frame(self) -> None:
        ov = OverlayWindow("初始")
        self.addCleanup(ov.close)
        frame = np.zeros((90, 160, 3), dtype=np.uint8)
        self.assertTrue(ov.show_frame(frame))
        self.assertIsNotNone(ov._last_pos_size)
        ov.show_text("已断开")
        self.assertFalse(ov.has_frame)
        self.assertIsNone(ov._last_pos_size)
        self.assertIsNone(ov.canvas.current_image())

    def test_click_through_preserves_window_position(self) -> None:
        ov = OverlayWindow("穿透测试")
        ov.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.addCleanup(ov.close)
        ov.move(QPoint(220, 140))
        ov.show()
        pos_before = ov.pos()
        ov.set_click_through(True)
        self.assertTrue(ov.click_through())
        self.assertEqual(ov.pos(), pos_before)


if __name__ == "__main__":
    unittest.main()
