# -*- coding: utf-8 -*-
"""回归：悬浮窗不得被启动画面的显式尺寸钳住。

历史（Tk 时代，A3/第 133 条）
-----------------------------
旧实现把 `show_fast_splash(root)` 建好的 Tk root **直接改造成悬浮窗**，而 splash
用 `_center(root, _FAST_SIZE=380x120)` 下过显式尺寸。Tk 的 `wm geometry "+x+y"` 只改
位置、不改尺寸——显式尺寸一旦设过，窗口就不再随内容自适应。于是悬浮窗恒为 380x120，
对方屏幕按 display_width 缩放后（361x203）只露出上面一条，用户报"启动后右上角的
屏幕小窗无法完整显示对方屏幕"。

v2.1 的现状（这条缺陷的成因已被架构消除）
-----------------------------------------
启动画面不再复用悬浮窗的根窗口：`main()` 用 `ui.splash.create_splash()` 建一个
**独立的** SplashWindow，界面就绪后由 `run()` 关掉；悬浮窗是 `OverlayWindow`
自己的窗口，从未被下过 splash 的尺寸。因此"尺寸被钳住"这条路径不存在了。

那这个文件还守什么
------------------
"启动画面不得把尺寸/位置语义泄漏给悬浮窗"。具体三条，都能在代码里坐实：
1. `run()` 必须把 splash 关掉（否则那个无边框+置顶+无任务栏的窗口会一直盖在
   屏幕正中，只能杀进程——ui-038 描述的那种幽灵窗）；
2. `run()` 仍必须接受并清理老调用方传进来的 Tk `root`（兼容口）；
3. `OverlayWindow` 的尺寸只由自己算（不读任何外部下发的显式尺寸）。

hermetic：`ViewerApp.__new__` + 记录型假对象，跑真实 `run()` 的启动编排
（_build_ui/_build_panel 等重活替换为桩）。
"""
import inspect
import threading
import unittest
from unittest import mock

import viewer


def _ensure_app():
    """创建（或复用）QApplication（Qt 控件必须有 app，否则进程级崩溃）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class _FakeSplash:
    """记录 close/deleteLater 的启动画面替身。"""

    def __init__(self):
        self.closed = False
        self.deleted = False

    def close(self):
        self.closed = True

    def deleteLater(self):      # noqa: N802 - Qt 命名
        self.deleted = True


class _FakeTkRoot:
    """老调用方传进来的 Tk 根窗（只记录 destroy）。"""

    def __init__(self):
        self.calls = []

    def destroy(self):
        self.calls.append(("destroy",))


class _FakePoller:
    tick = mock.MagicMock()
    save_due = mock.MagicMock()

    def start(self):
        pass

    def stop(self):
        pass

    def set_idle_interval(self, ms):
        pass


def _make_app():
    app = viewer.ViewerApp.__new__(viewer.ViewerApp)
    app.channels = []
    app.cfg = {"viewer": {}}
    app.running = True
    app.windows = mock.MagicMock()
    app._mainloop_ready = threading.Event()
    app._stop_hotkeys = lambda: None
    app._flush_pending_save = lambda: None
    app._poll_idle_ms = 15
    app._build_ui = lambda: None
    app._maybe_run_wizard = lambda: None
    app._build_panel = lambda: None
    app.start_hotkey = lambda: None
    app._refresh_overlay = lambda: None
    return app


class TestSplashHandover(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = _ensure_app()

    def _run(self, **kwargs):
        app = _make_app()
        with mock.patch.object(viewer, "_qt") as qt, \
                mock.patch.object(viewer.update_check, "start_background_check",
                                  lambda *a, **k: None):
            app_mod = mock.MagicMock()
            app_mod.Poller.return_value = mock.MagicMock()
            # exec() 立即返回：本测试只验编排，不真跑事件循环
            app_mod.ensure_app.return_value.exec.return_value = 0
            qt.return_value = app_mod
            app.run(**kwargs)
        return app

    def test_splash_closed_after_windows_built(self):
        """启动画面必须在窗口建好之后关掉，否则会压住悬浮窗。"""
        splash = _FakeSplash()
        self._run(splash_win=splash)
        self.assertTrue(splash.closed, "run() 没有关闭启动画面（幽灵窗）")
        self.assertTrue(splash.deleted, "启动画面只 close 未 deleteLater（对象泄漏）")

    def test_legacy_tk_root_is_destroyed(self):
        """兼容口：老调用方传 Tk root 时尽力销毁（两套消息循环不能共存）。"""
        root = _FakeTkRoot()
        self._run(root=root)
        self.assertEqual(root.calls, [("destroy",)],
                         "遗留的 Tk 根窗没有被销毁（会成为幽灵窗）")

    def test_dead_root_does_not_break_startup(self):
        """root 已被外部销毁（TclError）时照常启动，不得把启动打断。"""

        class _DeadRoot(_FakeTkRoot):
            def destroy(self):
                raise RuntimeError("application has been destroyed")

        app = self._run(root=_DeadRoot())   # 不应抛
        self.assertFalse(app.running, "启动编排没有走完")

    def test_splash_close_failure_does_not_break_startup(self):
        """splash.close() 抛错也不得打断启动。"""

        class _BadSplash(_FakeSplash):
            def close(self):
                raise RuntimeError("boom")

        app = self._run(splash_win=_BadSplash())   # 不应抛
        self.assertFalse(app.running, "启动编排没有走完")


class TestRunSourceGuards(unittest.TestCase):
    """源码守卫：编排写在 `run()` 里，不是只在测试夹具里成立。"""

    def test_run_closes_splash(self):
        src = inspect.getsource(viewer.ViewerApp.run)
        self.assertIn("splash_win", src, "run() 没有 splash 收尾参数")
        self.assertIn("deleteLater", src, "splash 只 close 未 deleteLater")

    def test_main_does_not_create_tk_splash(self):
        """启动画面必须是 Qt 的——Tk splash 与 Qt 主循环会抢同一个消息队列。

        用 AST 判断"有没有真的调用 `tk.Tk()`"，而不是在源码里搜字符串：
        `main()` 的注释里正解释这段历史，字符串匹配会被自己的注释误伤
        （本次实测踩到）。
        """
        import ast

        src = inspect.getsource(viewer.main)
        tk_calls = []
        for node in ast.walk(ast.parse(src.lstrip())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                base = node.func.value
                if (isinstance(base, ast.Name) and base.id == "tk"
                        and node.func.attr == "Tk"):
                    tk_calls.append(node.lineno)
        self.assertEqual(tk_calls, [],
                         "main() 仍建 Tk 根窗口（会与 Qt 主循环冲突成幽灵窗）")
        self.assertIn("create_splash", src, "main() 没有接 Qt 启动画面")

    def test_main_hands_dpi_over_before_window(self):
        """DPI 声明必须早于任何窗口（Windows 在第一个 HWND 时把感知等级定死）。"""
        src = inspect.getsource(viewer.main)
        self.assertLess(src.index("enable_dpi_awareness"),
                        src.index("create_splash"),
                        "DPI 声明晚于建窗口（第 36 条 / ui-020：此后声明必然失败）")


class TestOverlayNotDictatedBySplash(unittest.TestCase):
    """OverlayWindow 的尺寸只由自己算，不读任何外部下发的显式尺寸。"""

    @classmethod
    def setUpClass(cls):
        cls._app = _ensure_app()

    def test_overlay_ignores_external_geometry_string(self):
        from ui.viewer.overlay import OverlayWindow

        src = inspect.getsource(OverlayWindow)
        self.assertNotIn('geometry("', src,
                         "OverlayWindow 里出现 Tk 风格的 geometry 字符串下发")

    def test_overlay_resizes_by_frame_size(self):
        """尺寸来自画面 + 状态行，而不是某个外来的固定值。"""
        from ui.viewer.overlay import OverlayWindow

        src = inspect.getsource(OverlayWindow.show_frame)
        self.assertIn("resize(", src)
        self.assertIn("status_h", src, "窗口高度没有把状态行算进去（内容会被裁）")


if __name__ == "__main__":
    unittest.main()
