# -*- coding: utf-8 -*-
"""UI 端口契约测试：`Channel` 与 UI 层之间那道窄接口。

为什么这个测试重要
------------------
`Channel`（52 个方法、约 2000 行）是纯业务对象，却有 7 处必须叫醒界面。
旧实现让它直接持有 `ViewerApp` 并调私有方法（`owner._post_ui`、
`owner._panel_set_status`、`owner._cred_requests`、`owner.root`），于是业务对象
知道 UI 的内部结构，换框架就得改业务代码。

`ui/viewer/port.py` 把这 7 个点收成一个 `ViewerPort` 协议，`viewer.py` 里配了
一组"新名优先、旧名回退"的取用函数。本测试锁住两件事：

1. `ViewerPort` 的**行为**（不是形状）：只入队不执行、单条异常不打断后续、
   无界面时空方法的调用不抛；
2. `viewer.py` 的取用函数对**新旧两类 owner 都成立**——这是迁移期间两种形态
   并存的地基，一旦某个回退分支被误删，生产端会在运行时 `AttributeError`。
"""
import os
import queue
import threading
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import viewer  # noqa: E402
from ui.viewer import port as port_mod  # noqa: E402


class TestViewerPortScheduling(unittest.TestCase):
    """`post_ui` / `drain_ui` 的线程语义。"""

    def test_post_ui_does_not_execute_inline(self):
        """**只入队，不执行**。

        这条是整个迁移最硬的不变量：若 `post_ui` 在调用线程里直接跑回调，
        工作线程就会碰到 Qt 控件——那是随机崩溃，且常在退出时才崩。
        """
        p = port_mod.ViewerPort()
        ran = []
        p.post_ui(lambda: ran.append(1))
        self.assertEqual(ran, [], "post_ui 在调用线程里执行了回调（会跨线程碰控件）")

    def test_drain_runs_queued_callbacks(self):
        p = port_mod.ViewerPort()
        ran = []
        p.post_ui(lambda: ran.append(1))
        p.post_ui(lambda: ran.append(2))
        done = p.drain_ui()
        self.assertEqual(done, 2)
        self.assertEqual(ran, [1, 2])

    def test_drain_respects_limit(self):
        p = port_mod.ViewerPort()
        ran = []
        for i in range(10):
            p.post_ui(lambda i=i: ran.append(i))
        done = p.drain_ui(limit=3)
        self.assertEqual(done, 3)
        self.assertEqual(ran, [0, 1, 2])
        p.drain_ui(limit=100)
        self.assertEqual(len(ran), 10, "剩余回调未在下一次排空时执行")

    def test_drain_survives_callback_exception(self):
        """单条回调抛异常不得打断后续。

        真实场景：某个 UI 回调因为控件已销毁而抛错，若这里不隔离，
        同一次 poll 里排在它后面的回调全部丢失（表现为"界面某块不刷新"）。
        """
        p = port_mod.ViewerPort()
        ran = []

        def boom():
            raise RuntimeError("模拟控件已销毁")

        p.post_ui(boom)
        p.post_ui(lambda: ran.append("after"))
        with self.assertLogs("ui.viewer.port", level="WARNING"):
            p.drain_ui()
        self.assertEqual(ran, ["after"], "异常回调打断了后续回调")

    def test_drain_empty_queue_returns_zero(self):
        p = port_mod.ViewerPort()
        self.assertEqual(p.drain_ui(), 0)

    def test_post_ui_from_worker_thread(self):
        """工作线程投递后，主线程能排空到（验证队列本身线程安全）。"""
        p = port_mod.ViewerPort()
        ran = []
        t = threading.Thread(target=lambda: p.post_ui(lambda: ran.append(1)))
        t.start()
        t.join()
        p.drain_ui()
        self.assertEqual(ran, [1])


class TestViewerPortDefaults(unittest.TestCase):
    """无界面兜底：所有界面动作都必须是空操作，不能抛。"""

    def test_default_cfg_shape(self):
        p = port_mod.ViewerPort()
        self.assertIn("viewer", p.cfg)

    def test_cfg_is_preserved(self):
        cfg = {"viewer": {"display_width": 640}}
        p = port_mod.ViewerPort(cfg)
        self.assertIs(p.cfg, cfg)

    def test_bad_cfg_falls_back(self):
        for bad in (None, "not-a-dict", 42):
            p = port_mod.ViewerPort(bad)
            self.assertIsInstance(p.cfg, dict)

    def test_ui_actions_are_safe_noops(self):
        """无界面下（命令行模式 / 测试替身）调用界面动作不得抛。"""
        p = port_mod.ViewerPort()
        p.panel_set_status("就绪")
        p.panel_set_status("出错", error=True)
        p.on_peers_changed()
        p.ask_share_invite(None, "小明")
        p.save_channels()

    def test_has_required_attributes(self):
        p = port_mod.ViewerPort()
        self.assertIsInstance(p.cred_requests, queue.Queue)
        self.assertIsInstance(p.mainloop_ready, threading.Event)
        self.assertIsNotNone(p.ui_queue)


class _OldOwner:
    """旧形态 owner（只有私有名）——迁移期仍然存在，必须继续可用。"""

    def __init__(self):
        self.cfg = {"viewer": {}}
        self._cred_requests = queue.Queue()
        self._calls = []

    def _post_ui(self, fn):
        self._calls.append("post_ui")
        fn()

    def _panel_set_status(self, text, error=False):
        self._calls.append(("status", text, error))

    def _on_peers_changed(self):
        self._calls.append("peers")

    def _ask_share_invite(self, channel, requester):
        self._calls.append(("ask", requester))

    def _save_channels(self):
        self._calls.append("save")


class _NewOwner:
    """新形态 owner（端口契约名）——`viewer.ViewerApp` 迁移后的形状。"""

    def __init__(self):
        self.cfg = {"viewer": {}}
        self.cred_requests = queue.Queue()
        self.mainloop_ready = threading.Event()
        self._calls = []

    def post_ui(self, fn):
        self._calls.append("post_ui")
        fn()

    def panel_set_status(self, text, error=False):
        self._calls.append(("status", text, error))

    def on_peers_changed(self):
        self._calls.append("peers")

    def ask_share_invite(self, channel, requester):
        self._calls.append(("ask", requester))

    def save_channels(self):
        self._calls.append("save")


class TestOwnerAccessorsBridge(unittest.TestCase):
    """`viewer.py` 里那组取用函数必须对新旧两类 owner 都成立。

    这是迁移期的**地基**：某个回退分支被误删，生产端会在运行时 AttributeError，
    而单测若只覆盖新形态就发现不了。
    """

    def test_cred_queue_both_shapes(self):
        old, new = _OldOwner(), _NewOwner()
        self.assertIs(viewer._cred_queue_of(old), old._cred_requests)
        self.assertIs(viewer._cred_queue_of(new), new.cred_requests)

    def test_post_ui_both_shapes(self):
        old, new = _OldOwner(), _NewOwner()
        self.assertEqual(viewer._post_ui_of(old).__name__, "_post_ui")
        self.assertEqual(viewer._post_ui_of(new).__name__, "post_ui")

    def test_all_accessors_resolve_callable(self):
        for owner in (_OldOwner(), _NewOwner()):
            for fn in (viewer._post_ui_of, viewer._ask_share_of,
                       viewer._panel_status_of, viewer._on_peers_changed_of,
                       viewer._save_channels_of):
                self.assertTrue(callable(fn(owner)),
                                "%s 对 %s 未解析出可调用对象"
                                % (fn.__name__, type(owner).__name__))

    def test_accessor_result_is_usable(self):
        """解析出来的可调用对象必须能真的用（不只是"不是 None"）。"""
        new = _NewOwner()
        viewer._panel_status_of(new)("消息", error=True)
        viewer._ask_share_of(new)(None, "小红")
        self.assertIn(("status", "消息", True), new._calls)
        self.assertIn(("ask", "小红"), new._calls)


class TestAccessorsRejectAutoGeneratedAttrs(unittest.TestCase):
    """Mock 的自动属性不得被当成"新名存在"。

    这是一次**真回归**的固化：最初的回退逻辑写的是
    `getattr(owner, "ask_share_invite", None) is not None → 用它`，
    而 `MagicMock` 对任意属性名都返回子 Mock（且 callable），于是新名永远
    "存在"，真实方法一次都不会被调用。实测让 `tests/test_v2_room.py` 的两个
    用例从绿变红（`_ask_share_invite` 被调用 0 次）。

    判据因此改为"属性真实定义在实例或类层次上"，本类锁住这一点。
    """

    def test_magicmock_owner_falls_back_to_old_name(self):
        from unittest import mock

        owner = mock.MagicMock()
        # 新名在 Mock 上是自动生成的，必须被识破
        self.assertFalse(viewer._has_real_attr(owner, "ask_share_invite"))
        got = viewer._ask_share_of(owner)
        self.assertIs(got, owner._ask_share_invite,
                      "MagicMock owner 未回退到旧名（新名被误判为存在）")

    def test_real_attr_detection(self):
        class Cls:
            def new_style(self):
                pass

        obj = Cls()
        self.assertTrue(viewer._has_real_attr(obj, "new_style"))
        self.assertFalse(viewer._has_real_attr(obj, "not_there"))

    def test_instance_attribute_detection(self):
        """实例上直接挂的属性也算真实定义（测试替身常用这种写法）。"""
        class Holder:
            pass

        obj = Holder()
        obj.dynamic_name = lambda: None
        self.assertTrue(viewer._has_real_attr(obj, "dynamic_name"))

    def test_inherited_attribute_detection(self):
        class Base:
            def base_method(self):
                pass

        class Child(Base):
            pass

        self.assertTrue(viewer._has_real_attr(Child(), "base_method"),
                        "继承来的属性未被识别为真实定义")


class TestNoDirectUiPoking(unittest.TestCase):
    """`Channel` 不得再直接摸 owner 的 UI 私有成员。

    用 AST 静态检查而不是运行时：这类回退往往只在某个冷门分支才执行，
    运行时测不到，但代码审查时一眼能看出来。
    """

    def test_channel_does_not_reference_owner_ui_privates(self):
        import re
        with open("viewer.py", encoding="utf-8") as f:
            src = f.read()
        import ast
        tree = ast.parse(src)
        chan = next(n for n in tree.body
                    if isinstance(n, ast.ClassDef) and n.name == "Channel")
        body = ast.get_source_segment(src, chan) or ""
        forbidden = ("owner._cred_requests", "owner._post_ui",
                     "owner._panel_set_status", "owner._on_peers_changed",
                     "owner._ask_share_invite", "owner._save_channels")
        # 兼容回退函数在模块级（不在 Channel 类体内），所以类体里应当一处不剩
        hits = [name for name in forbidden if name in body]
        self.assertEqual(hits, [],
                         "Channel 仍直接引用 owner 的 UI 私有成员：%s" % hits)
        # 反向确认：取用函数确实存在于模块级（否则上一条等于没测）
        self.assertTrue(re.search(r"def _cred_queue_of\(", src))


if __name__ == "__main__":
    unittest.main()
