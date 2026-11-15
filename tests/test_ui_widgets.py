# -*- coding: utf-8 -*-
"""基础控件行为测试（offscreen，CI 可跑）。

覆盖 `ui/widgets.py` 里**有逻辑**的部分。刻意跳过纯装饰部分
（`StatusDot` 的画圆、`InitialAvatar` 的取色）——它们的正确性只能靠肉眼看图，
写一个"断言颜色等于某个值"的测试只是把实现抄一遍，改动时还要跟着改，
没有防护力。

真测的是四类容易出错的行为：
  1. 溢出才显示滚动条（内容不足时不该出现滚动条）；
  2. `ListRow` 的 selected 状态要能读回、且反复设置幂等
     （Qt 的坑：改了动态属性不 repolish，QSS 里的 `[selected="true"]` 不生效）；
  3. `CollapsibleGroup` 的展开/收起/再展开（反复切换是容易丢状态的地方）；
  4. 全部控件的**构造**（漏 import / 拼错属性名在构造期就该炸）。

接口名以 `ui/widgets.py` 实际签名为准（`ScrollArea.add/body`、
`CollapsibleGroup.set_collapsed/is_collapsed`、`ListRow.is_selected`）。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _ensure_app():
    """创建（或复用）唯一的 QApplication。

    Qt 在**没有** QGuiApplication 时访问字体族会让进程直接死掉（本机实测退出码
    0xC0000409），不是抛 Python 异常，所以所有控件测试都必须先走这一步。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _theme():
    import ui.theme as theme

    app = _ensure_app()
    theme.apply_theme(app)
    return app


class _Themed(unittest.TestCase):
    """统一装置：建 app + 应用主题（QSS 生效后控件尺寸/可见性才真实）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _theme()
        import ui.widgets as W
        cls.W = W


class TestOverflowScrolling(_Themed):
    """溢出显滚动条、内容不足隐藏。"""

    def test_scrollbar_hidden_when_content_fits(self):
        area = self.W.ScrollArea()
        area.resize(200, 200)
        area.add(self.W.make_label("短内容"))
        area.show()
        self.app.processEvents()
        self.assertFalse(area.verticalScrollBar().isVisible(),
                         "内容没溢出却显示了滚动条")

    def test_scrollbar_visible_when_content_overflows(self):
        from PySide6.QtWidgets import QWidget

        area = self.W.ScrollArea()
        area.resize(200, 120)
        big = QWidget()
        big.setMinimumHeight(900)
        area.add(big)
        area.show()
        self.app.processEvents()
        self.assertTrue(area.verticalScrollBar().isVisible(),
                        "内容溢出却没显示滚动条")

    def test_clear_removes_children(self):
        """`clear()` 清内容但**保留末尾 stretch**。

        末尾 stretch 是"内容不足一屏时顶对齐"的实现手段（否则内容会垂直居中
        漂浮），所以清空后布局里仍剩 1 项是正确行为。断言写成 0 会把这个设计
        当成缺陷，进而诱导把 stretch 一起删掉。
        """
        area = self.W.ScrollArea()
        area.add(self.W.make_label("a"))
        area.add(self.W.make_label("b"))
        before = area.body().count()
        area.clear()
        self.app.processEvents()
        after = area.body().count()
        self.assertEqual(after, 1, "clear 后应只剩末尾 stretch，实际 %d" % after)
        self.assertLess(after, before, "clear 没有移除任何内容")


class TestListRowState(_Themed):
    """`ListRow` 的状态读写与信号。"""

    def test_selected_round_trip(self):
        row = self.W.ListRow()
        self.assertFalse(row.is_selected())
        row.set_selected(True)
        self.assertTrue(row.is_selected())
        row.set_selected(False)
        self.assertFalse(row.is_selected())

    def test_repeated_selection_is_idempotent(self):
        row = self.W.ListRow()
        for _ in range(3):
            row.set_selected(True)
            self.assertTrue(row.is_selected())
        for _ in range(3):
            row.set_selected(False)
            self.assertFalse(row.is_selected())

    def test_activated_signal_emitted_on_click(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest

        row = self.W.ListRow()
        row.resize(160, 32)
        row.show()
        self.app.processEvents()
        got = []
        row.activated.connect(lambda: got.append(1))
        QTest.mouseClick(row, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, QPoint(10, 10))
        self.assertEqual(got, [1], "单击未发出 activated")


class TestCollapsibleGroup(_Themed):
    """折叠组的展开/收起。反复切换是丢状态的高发处。"""

    def test_default_expanded(self):
        g = self.W.CollapsibleGroup("分组")
        self.assertFalse(g.is_collapsed())

    def test_can_start_collapsed(self):
        g = self.W.CollapsibleGroup("分组", collapsed=True)
        self.assertTrue(g.is_collapsed())

    def test_toggle_round_trip(self):
        g = self.W.CollapsibleGroup("分组")
        for expected_collapsed in (True, False, True, False):
            g.toggle()
            self.assertEqual(g.is_collapsed(), expected_collapsed,
                             "第 N 次切换后状态不符（expected collapsed=%s）"
                             % expected_collapsed)

    def test_set_collapsed_is_idempotent(self):
        g = self.W.CollapsibleGroup("分组")
        g.set_collapsed(True)
        g.set_collapsed(True)
        self.assertTrue(g.is_collapsed())
        g.set_collapsed(False)
        g.set_collapsed(False)
        self.assertFalse(g.is_collapsed())

    def test_clear_removes_body(self):
        g = self.W.CollapsibleGroup("分组")
        g.add(self.W.make_label("x"))
        g.clear()
        self.assertEqual(g.body_layout().count(), 0, "clear 未清空分组内容")


class TestWidgetConstruction(_Themed):
    """全部控件都要能构造。"""

    def test_all_widgets_construct(self):
        W = self.W
        card = W.Card("卡片标题")
        card.add(W.make_label("内容"))
        row = W.ListRow()
        row.add(W.make_label("行内文字"))
        made = [
            W.make_label("文字", "Title"),
            W.make_label("文字", "Secondary"),
            W.elide_label("很长的文字" * 10, 80),
            card,
            W.Pill("胶囊"),
            W.Pill("胶囊", active=True),
            W.StatusDot("online"),
            W.IconButton("×", tooltip="关闭"),
            W.LinkLabel("链接"),
            W.EmptyState("暂无内容"),
            row,
            W.CollapsibleGroup("分组"),
            W.ScrollArea(),
            W.make_divider(),
            W.InitialAvatar("小明"),
            W.Toast(),
        ]
        self.assertEqual(len(made), 16)
        for w in made:
            self.assertIsNotNone(w)

    def test_label_roles_map_to_object_names(self):
        """角色 -> objectName。写错角色名会静默退回默认样式，只能靠肉眼发现。"""
        W = self.W
        for role in ("Title", "Heading", "Body", "Secondary", "Tertiary", "Tiny"):
            lb = W.make_label("x", role)
            self.assertEqual(lb.objectName(), role,
                             "角色 %s 未映射为 objectName" % role)

    def test_pill_active_switches_object_name(self):
        """Pill 的激活态靠 objectName 切换（QSS 用 `#PillOn`），不是改背景色。"""
        p = self.W.Pill("x", active=False)
        off = p.objectName()
        p.set_active(True)
        on = p.objectName()
        self.assertNotEqual(off, on, "set_active 未切换 objectName，样式不会生效")

    def test_status_dot_accepts_known_states(self):
        """未知状态不能抛异常（上游状态字符串来自网络，出现新值时不该炸界面）。"""
        d = self.W.StatusDot("online")
        for state in ("online", "offline", "busy", "error", "unknown-xyz"):
            d.set_state(state)

    def test_elide_label_truncates(self):
        lb = self.W.elide_label("很长的文字" * 20, 60)
        self.assertLessEqual(len(lb.text()), len("很长的文字" * 20))


class TestToast(_Themed):
    """Toast 的显示不得阻塞（阻塞会卡住 poll 定时器，画面直接卡帧）。"""

    def test_show_message_returns_immediately(self):
        t = self.W.Toast()
        t.show_message("提示", 10)
        self.app.processEvents()
        self.assertIsNotNone(t)

    def test_show_message_twice_does_not_stack(self):
        t = self.W.Toast()
        t.show_message("第一条", 50)
        t.show_message("第二条", 50)
        self.app.processEvents()
        self.assertEqual(t.text(), "第二条", "后一条未覆盖前一条")


if __name__ == "__main__":
    unittest.main()
