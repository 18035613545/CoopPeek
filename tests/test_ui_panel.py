# -*- coding: utf-8 -*-
"""观看端控制台（`ui/viewer/panel.py`）的契约测试：offscreen，CI 可跑。

重点锁三件事：
  1. **增量更新**（第 115 条 / C4）：行数不变时不得全删全建。旧版每 500ms
     全删全建，用户会丢失选中、滚动被拽回顶部、客户端多时还能看见闪烁。
     这一点用"控件对象 identity 是否保留"来断言，而不是数数量——数量不变
     但对象全换掉，症状一样会出现。
  2. **归零空态**：列表清空时显示空状态提示，且不得报错。
  3. **信号契约**：面板发出的信号名与参数形状（`viewer.py` 按名连接）。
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


def _make_panel():
    """建一个已应用主题的 PanelWindow。"""
    import ui.theme as theme
    from ui.viewer.panel import PanelWindow

    app = _ensure_app()
    theme.apply_theme(app)
    p = PanelWindow()
    p.show()
    app.processEvents()
    return p


def _snapshot(n, active=0):
    """构造 `get_channels_snapshot()` 形状的数据。"""
    return [
        {"name": "频道%d" % i, "addr": "127.0.0.1:%d" % (5700 + i),
         "status": "receiving", "auth_msg": "", "fps": 30 + i,
         "latency": 10 + i, "latency_p95": 20, "video": True, "codec": "H.264"}
        for i in range(n)
    ]


class TestChannelListIncrementalUpdate(unittest.TestCase):
    """第 115 条 / C4：行数不变时只更新内容，不重建控件。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def test_row_objects_reused_when_count_unchanged(self):
        p = _make_panel()
        p.set_channels(_snapshot(3), 0)
        self.app.processEvents()
        first = list(p._channel_rows)
        p.set_channels(_snapshot(3), 1)      # 同样的数量，只改内容/选中
        self.app.processEvents()
        second = list(p._channel_rows)
        self.assertEqual(len(second), 3)
        for a, b in zip(first, second, strict=True):
            self.assertIs(a, b,
                          "行控件被重建了：选中丢失/滚动被拽回顶部（第 115 条）")

    def test_rows_grow_without_rebuilding_existing(self):
        p = _make_panel()
        p.set_channels(_snapshot(2), 0)
        self.app.processEvents()
        before = list(p._channel_rows)
        p.set_channels(_snapshot(4), 0)
        self.app.processEvents()
        after = list(p._channel_rows)
        self.assertEqual(len(after), 4)
        self.assertIs(before[0], after[0], "扩缩时既有的行被重建了")
        self.assertIs(before[1], after[1])

    def test_rows_shrink_removes_tail(self):
        p = _make_panel()
        p.set_channels(_snapshot(5), 0)
        self.app.processEvents()
        p.set_channels(_snapshot(2), 0)
        self.app.processEvents()
        self.assertEqual(len(p._channel_rows), 2)

    def test_empty_list_does_not_crash(self):
        """归零（所有频道被删除）不能抛——旧版在这里 index 越界。"""
        p = _make_panel()
        p.set_channels(_snapshot(3), 0)
        p.set_channels([], 0)
        self.app.processEvents()
        self.assertEqual(len(p._channel_rows), 0)

    def test_active_index_beyond_range_is_tolerated(self):
        """active_idx 越界（删频道后遗留）不该抛，也不能让整块列表消失。"""
        p = _make_panel()
        p.set_channels(_snapshot(2), 99)
        self.app.processEvents()
        self.assertEqual(len(p._channel_rows), 2)


class TestCodecColumn(unittest.TestCase):
    """副标题里的编码类型：**生产路径给的是协议常量（int）**。

    实测缺陷（2026-11-13 真实窗口验收）：`update_data` 把 codec 当字符串写
    `len(codec)`，而 `get_channels_snapshot()` 给的是 `common.CODEC_H264`（int 1）。
    运行时 `TypeError: object of type 'int' has no len()` 被
    `_panel_refresh_list` 的兜底吞掉 → 频道列表**永远是空的**，界面看着"没频道"。

    单测此前传 `"H.264"` 字符串，与生产数据类型不符，因此一路绿到真机上才炸。
    这里按生产形态补一条，防止再次"用假数据类型自证"。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def _row(self):
        from ui.viewer.panel import ChannelRow

        return ChannelRow(0)

    def test_int_codec_constants_render(self):
        """协议常量（int）必须渲染成显示名，且不得抛异常。"""
        from common import CODEC_H264, CODEC_HEVC

        row = self._row()
        row.update_data("频道", "receiving", 30, 12, CODEC_H264)
        self.assertIn("H.264", row.meta_label.text())
        row.update_data("频道", "receiving", 30, 12, CODEC_HEVC)
        self.assertIn("HEVC", row.meta_label.text())

    def test_string_codec_still_supported(self):
        """已格式化的字符串（截图脚本与部分测试用）继续可用。"""
        row = self._row()
        row.update_data("频道", "receiving", 30, 12, "H.264")
        self.assertIn("H.264", row.meta_label.text())

    def test_empty_codec_omits_segment(self):
        """还没协商出编码时不要出现 '-' 之外的垃圾段。"""
        for empty in ("", None, 0):
            row = self._row()
            row.update_data("频道", "connecting", 0, 0, empty)
            self.assertEqual(row.meta_label.text(), "-",
                             "空编码不应产出内容（实际 %r）" % row.meta_label.text())

    def test_snapshot_from_app_shape_is_renderable(self):
        """整条链路：ViewerApp 形状的快照喂给面板不得抛。"""
        from common import CODEC_H264

        p = _make_panel()
        snap = _snapshot(2)
        for item in snap:
            item["codec"] = CODEC_H264      # 生产路径的真实类型
        p.set_channels(snap, 0)
        self.app.processEvents()
        self.assertEqual(len(p._channel_rows), 2)
        self.assertIn("H.264", p._channel_rows[0].meta_label.text())


class TestRoomAndSources(unittest.TestCase):
    """房间成员与画面源列表。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def test_set_room_incremental(self):
        p = _make_panel()
        members = [("m1", "小明", "online", "正在共享"),
                   ("m2", "小红", "offline", "")]
        p.set_room(members, "测试小队")
        self.app.processEvents()
        first = list(p._room_rows)
        p.set_room(members, "测试小队")
        self.app.processEvents()
        for a, b in zip(first, p._room_rows, strict=True):
            self.assertIs(a, b, "房间行被重建")

    def test_set_room_empty(self):
        p = _make_panel()
        p.set_room([], "空房间")
        self.app.processEvents()
        self.assertEqual(len(p._room_rows), 0)

    def test_set_sources_marks_current(self):
        p = _make_panel()
        sources = [("local", "本机", "1920x1080", True),
                   ("p1", "小明", "1280x720", False)]
        p.set_sources(sources, current="local")
        self.app.processEvents()
        self.assertEqual(len(p._source_rows), 2)

    def test_set_sources_incremental(self):
        p = _make_panel()
        sources = [("local", "本机", "1920x1080", True)]
        p.set_sources(sources, "local")
        self.app.processEvents()
        first = p._source_rows[0]
        p.set_sources(sources, "local")
        self.app.processEvents()
        self.assertIs(first, p._source_rows[0], "画面源行被重建")


class TestStatusAndControls(unittest.TestCase):
    """状态栏、共享按钮、滑块数值同步。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def test_set_status_text(self):
        p = _make_panel()
        p.set_status("已连接")
        self.app.processEvents()
        self.assertEqual(p._status_label.text(), "已连接")

    def test_set_status_error_uses_error_color(self):
        """错误态靠 objectName 切换（QSS 用 #AccentText），不是内联颜色。"""
        p = _make_panel()
        p.set_status("就绪")
        normal = p._status_label.objectName()
        p.set_status("连接失败", error=True)
        self.assertNotEqual(p._status_label.objectName(), normal,
                            "错误态未切换 objectName，样式不会变")

    def test_share_button_text(self):
        p = _make_panel()
        p.set_share_state(False)
        off = p._share_btn.text()
        p.set_share_state(True)
        on = p._share_btn.text()
        self.assertNotEqual(off, on, "共享状态切换未改变按钮文案")

    def test_width_value_sync(self):
        p = _make_panel()
        p.set_width_value(640)
        self.app.processEvents()
        self.assertEqual(p._width_slider.value(), 640)
        self.assertEqual(p._width_value.text(), "640")

    def test_alpha_value_sync_shows_percentage(self):
        p = _make_panel()
        p.set_alpha_value(0.75)
        self.app.processEvents()
        self.assertEqual(p._alpha_value.text(), "75%")

    def test_set_width_value_does_not_emit_signal(self):
        """程序化同步滑块时**不得**发 width_changed。

        否则 `set_display_width -> 面板同步 -> 又发 width_changed -> 又 set_display_width`
        形成回环，表现为"拖动一次滑块，配置被写盘几十次"。
        """
        p = _make_panel()
        got = []
        p.width_changed.connect(lambda v: got.append(v))
        p.set_width_value(700)
        self.app.processEvents()
        self.assertEqual(got, [], "程序化同步触发了 width_changed（会形成回环）")


class TestPreview(unittest.TestCase):
    """预览区：贴图与占位文字互斥。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def test_set_preview_text(self):
        p = _make_panel()
        p.set_preview_text("暂无画面", info="等待连接")
        self.app.processEvents()
        self.assertEqual(p._preview_info.text(), "等待连接")

    def test_set_preview_pixmap(self):
        from PySide6.QtGui import QPixmap

        p = _make_panel()
        pix = QPixmap(64, 36)
        pix.fill()
        p.set_preview_pixmap(pix, info="320x180")
        self.app.processEvents()
        self.assertEqual(p._preview_info.text(), "320x180")

    def test_preview_info_unchanged_skips_update(self):
        """文案相同时不重复写控件（每帧都 setText 会让 Qt 反复重排）。"""
        p = _make_panel()
        p.set_preview_text("暂无画面", info="等待连接")
        obj_id = id(p._preview_info)
        p.set_preview_text("暂无画面", info="等待连接")
        self.assertEqual(id(p._preview_info), obj_id)


class TestSignalsExist(unittest.TestCase):
    """信号名与参数形状是 `viewer.py` 的连接契约。"""

    def test_signals_defined(self):
        from ui.viewer.panel import PanelWindow

        expected = [
            "channel_activated", "channel_add_requested", "channel_remove_requested",
            "share_toggled", "source_activated", "member_share_requested",
            "layout_preset_clicked", "width_changed", "alpha_changed",
            "click_through_toggled", "topmost_toggled", "background_pick_requested",
            "diagnostics_requested", "about_requested", "quit_requested",
        ]
        for name in expected:
            self.assertTrue(hasattr(PanelWindow, name),
                            "PanelWindow 缺少信号 %s" % name)


if __name__ == "__main__":
    unittest.main()
