# -*- coding: utf-8 -*-
"""第 91 条回归：面板列表/预览刷新函数体必须有异常兜底，且兜底后续排定时器不得丢。

旧路径：`_panel_refresh_list` / `_panel_refresh_preview` 的函数体（tree.delete/insert、
cv2.cvtColor/Image.fromarray/resize/PhotoImage/configure 等）全裸奔，只有末尾续排的
`self.panel.after(...)` 包了 try。任一函数体操作抛异常（一帧异常形状的解码图像、Treeview
内部 Tcl 错误）会在续排 after 之前逃出 → 该刷新永久停更（fps/状态陈旧、源列表不再更新、
预览定格），而悬浮窗仍正常动 → 程序看着「半活」。对照 `_show_frame` 本就有 try 兜底。

修复：把函数体裹进 try/except/finally——except 记录异常（log.warning, exc_info）并跳过本次，
finally **保证**续排 `after` 定时器（列表分支还复位 `_panel_suppress_select`，避免中途抛出后
选中抑制卡死）。

v2.1 订正：续排机制由 Tk 的 `self.panel.after(ms, fn)` 改为
`QTimer.singleShot(ms, panel, fn)`（见 `viewer._schedule_panel_refresh`）。**要守的规则
没有变**——函数体抛异常时异常必须被吞并记录、续排仍须发生、`_panel_suppress_select`
必须复位；变的只是"续排"这一动作的落点。因此断言口径改为：patch
`_schedule_panel_refresh` 记录调用（列表 500ms、预览 200ms）。

hermetic：用 ViewerApp.__new__ 构造实例（绕开真实窗口/接收线程），mock 出会在函数体
中途抛异常的依赖（panel.set_channels / cv2.resize），断言——异常被吞且记录、
续排仍被调用、抑制标志复位。范式同 test_item61_timer.py（__new__ + lambda/MagicMock）。
"""
import threading
import unittest
from unittest import mock

import numpy as np

import viewer

viewer._load_heavy()  # A3（第 133 条）：本文件 patch 真实 cv2 的属性，先触发惰性加载


class _FakePanel:
    """假面板：`isVisible()` 常真；`set_channels` 可被设成抛异常。"""

    def __init__(self):
        self.calls = []
        self.visible = True
        self.set_channels_error = None
        self.preview_error = None

    # v2.1：续排不再走 panel.after，改由 app._schedule_panel_refresh 记录
    def isVisible(self):        # noqa: N802 - Qt 命名
        return self.visible

    def set_channels(self, snapshot, active_idx):
        if self.set_channels_error is not None:
            raise self.set_channels_error

    def set_preview_pixmap(self, pix, info):
        if self.preview_error is not None:
            raise self.preview_error

    def set_preview_text(self, text, info):
        if self.preview_error is not None:
            raise self.preview_error


def _ensure_app():
    """创建（或复用）QApplication。

    v2.1：预览路径会碰 QPixmap，而 Qt 在**没有** QGuiApplication 时创建 QPixmap
    不是抛 Python 异常，而是直接让进程死掉（退出码 0xC0000409）。所以本文件必须
    在跑用例前把 app 建好——`_preview_pixmap` 内部吞异常，兜不住这种进程级崩溃。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _snapshot():
    return [{"status": "receiving", "name": "alice", "addr": "1.2.3.4:5700",
             "fps": 30.0, "latency": 0, "video": False, "codec": None}]


def _list_app(tree):
    """构造一个最小可用的 ViewerApp（仅 _panel_refresh_list 所需属性）。"""
    app = viewer.ViewerApp.__new__(viewer.ViewerApp)
    app.running = True
    app.panel = _FakePanel()
    app._panel_visible = lambda: True
    app.get_channels_snapshot = lambda: _snapshot()
    app._panel_known_count = 1
    app.active_idx = 0
    app._panel_selected = 0
    app._panel_suppress_select = False
    app._tree = tree
    app._sync_share_button = lambda: None
    app._panel_refresh_sources = lambda: None
    app._panel_refresh_room = lambda: None
    app.panel.calls = []
    # 续排记录器：替代 Tk 时代的 panel.after（规则不变，落点变了）
    app._schedule_panel_refresh = lambda fn, ms: app.panel.calls.append((ms, fn))
    return app


class TestPanelRefreshListGuard(unittest.TestCase):
    def test_reschedules_after_when_body_raises(self):
        # 核心：tree.delete 在 _panel_suppress_select=True 之后抛异常 → 续排 after 仍须执行，
        # 抑制标志须被 finally 复位，异常须被记录（非静默杀死刷新循环）。
        tree = mock.MagicMock()
        tree.yview.return_value = (0.0,)
        tree.get_children.return_value = ()
        app = _list_app(tree)
        # 函数体中途抛出（v2.1 的列表刷新走 panel.set_channels）
        app.panel.set_channels_error = RuntimeError("boom")
        app._panel_suppress_select = True                # 模拟体内已置 True（抛出在其后）
        with mock.patch.object(viewer, "log") as mlog:
            app._panel_refresh_list()
        self.assertEqual(len(app.panel.calls), 1)        # 续排仍被调用（未永久停更）
        self.assertEqual(app.panel.calls[0][0], 500)
        self.assertFalse(app._panel_suppress_select)     # finally 复位抑制标志（未卡死选中）
        self.assertTrue(mlog.warning.called)             # 异常被记录（非静默）

    def test_normal_path_reschedules_and_clears_suppress(self):
        # 正控：无异常时照常续排，抑制标志为 False。
        tree = mock.MagicMock()
        tree.yview.return_value = (0.0,)
        tree.get_children.return_value = ()
        app = _list_app(tree)
        app._panel_refresh_list()
        self.assertEqual(len(app.panel.calls), 1)
        self.assertEqual(app.panel.calls[0][0], 500)
        self.assertFalse(app._panel_suppress_select)


class TestPanelRefreshPreviewGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _ensure_app()

    def _preview_app(self):
        app = viewer.ViewerApp.__new__(viewer.ViewerApp)
        app.running = True
        app.panel = _FakePanel()
        app.panel.calls = []
        app._schedule_panel_refresh = lambda fn, ms: app.panel.calls.append((ms, fn))
        app._panel_visible = lambda: True
        app.active_idx = 0
        app._panel_selected = None
        app._panel_last_idx = -1
        app._panel_last_serial = -1
        app._panel_photo = None
        app._preview_label = mock.MagicMock()
        app._preview_info = mock.MagicMock()
        ch = mock.MagicMock()
        ch.lock = threading.RLock()
        ch.name = "alice"
        ch.status = "receiving"
        ch.frame_serial = 5
        # 真实小帧：阶段 A1 起先走 cv2.resize（真实实现），cvtColor 随后被 patch 抛异常。
        ch.last_frame = np.zeros((4, 4, 3), np.uint8)
        app.channels = [ch]
        return app

    def test_reschedules_after_when_decode_raises(self):
        # 核心：面板渲染抛异常（Qt 下真正的落点是 set_preview_pixmap）→
        # 续排仍须执行、异常被记录，预览刷新循环不死。
        # 注意不能靠 cv2/QImage 诱发：没有 QGuiApplication 时 QPixmap 是**进程级崩溃**
        # （0xC0000409），不是 Python 异常，测试会直接带走整个 runner。
        app = self._preview_app()
        app.panel.preview_error = RuntimeError("bad shape")
        with mock.patch.object(viewer, "log") as mlog:
            app._panel_refresh_preview()
        self.assertEqual(len(app.panel.calls), 1)        # 续排仍被调用（未永久停更）
        self.assertEqual(app.panel.calls[0][0], 200)
        self.assertTrue(mlog.warning.called)             # 异常被记录（非静默）


if __name__ == "__main__":
    unittest.main()
