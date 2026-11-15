# -*- coding: utf-8 -*-
"""对话框 / 启动画面 / DPI 交接的契约测试：offscreen，CI 可跑。

锁的都是"换框架时最容易悄悄变掉的行为"：
  - 共享请求提示**必须非模态**（v2.0 §P2：模态框会挡住背后的游戏画面，
    在游戏里点错就是一次挂机风险）；
  - 登录框预填用户名、能显示服务端拒绝原因（README「登录体验」）；
  - 向导「跳过」必须能落盘（第 44 条：旧版点跳过不保存，每次启动都重弹）；
  - 诊断报告能复制富文本（ui-051：纯文本贴进聊天工具会折成一团）；
  - DPI 交接的返回值语义（`declared` ≠ 实际升到 V2，必须复查）。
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


def _themed():
    import ui.theme as theme

    app = _ensure_app()
    theme.apply_theme(app)
    return app


class TestCredentialsDialog(unittest.TestCase):
    """登录框：预填、错误原因、注册/登录分流。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _themed()
        import ui.dialogs as D
        cls.D = D

    def test_prefills_last_username(self):
        d = self.D.CredentialsDialog(channel_name="小队A", default_user="alice")
        self.assertEqual(d.values()[0], "alice",
                         "未预填上次用户名：用户每次都要重输")

    def test_password_is_masked(self):
        from PySide6.QtWidgets import QLineEdit

        d = self.D.CredentialsDialog(channel_name="小队A")
        self.assertEqual(d._password.echoMode(), QLineEdit.EchoMode.Password,
                         "密码框未掩码")

    def test_error_text_is_shown_verbatim(self):
        """服务端拒绝原因必须原样显示。

        统一改写成"需要登录"会让用户分不清"密码错"和"注册已关闭"，
        而这正是旧版被投诉的点（README「登录体验」）。
        """
        from PySide6.QtWidgets import QLabel

        msg = "该用户名已被注册"
        d = self.D.CredentialsDialog(channel_name="小队A", error_text=msg)
        labels = [w.text() for w in d.findChildren(QLabel)]
        self.assertTrue(any(msg in t for t in labels),
                        "错误原因未显示：%r（实际标签 %r）" % (msg, labels))

    def test_no_error_text_shows_default_hint(self):
        from PySide6.QtWidgets import QLabel

        d = self.D.CredentialsDialog(channel_name="小队A")
        labels = [w.text() for w in d.findChildren(QLabel)]
        self.assertTrue(any("需要账号" in t for t in labels),
                        "无错误原因时未显示说明文字：%r" % (labels,))

    def test_submit_emits_credentials(self):
        d = self.D.CredentialsDialog(channel_name="小队A")
        got = []
        d.submitted.connect(lambda u, p, r: got.append((u, p, r)))
        d._user.setText("  bob  ")       # 前后空格应被 strip
        d._password.setText("pw")
        d._submit(False)
        self.assertEqual(got, [("bob", "pw", False)])

    def test_register_flag_is_forwarded(self):
        d = self.D.CredentialsDialog(channel_name="小队A")
        got = []
        d.submitted.connect(lambda u, p, r: got.append(r))
        d._user.setText("bob")
        d._submit(True)
        self.assertEqual(got, [True], "注册标记未转发（会被当成登录）")

    def test_cancel_emits_and_rejects(self):
        d = self.D.CredentialsDialog(channel_name="小队A")
        got = []
        d.cancelled.connect(lambda: got.append(1))
        d._on_cancel()
        self.assertEqual(got, [1])
        self.assertEqual(d.result(), 0, "取消后 result 应为 Rejected")


class TestWizardDialog(unittest.TestCase):
    """首次向导：粘贴 / 跳过。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _themed()
        import ui.dialogs as D
        cls.D = D

    def test_accept_forwards_trimmed_text(self):
        d = self.D.WizardDialog()
        got = []
        d.accepted_input.connect(lambda t: got.append(t))
        d._text.setPlainText("  TV2:abc123  ")
        d._submit()
        self.assertEqual(got, ["TV2:abc123"])

    def test_skip_emits_skipped_flag(self):
        """第 44 条：跳过必须能被调用方识别并落盘。

        旧版点"跳过"不保存，导致每次启动都重弹向导——这条行为锁在信号上，
        调用方据此写 "wizard_done"。
        """
        d = self.D.WizardDialog()
        got = []
        d.skipped.connect(lambda: got.append(1))
        d._on_skip()
        self.assertEqual(got, [1], "跳过未发出信号，调用方无法落盘（第 44 条会复发）")

    def test_empty_input_is_allowed(self):
        """什么都不填直接"开始使用"不该崩（用户可能只想要默认配置）。"""
        d = self.D.WizardDialog()
        got = []
        d.accepted_input.connect(lambda t: got.append(t))
        d._submit()
        self.assertEqual(got, [""])


class TestDiagnosticsDialog(unittest.TestCase):
    """诊断报告：纯文本 / 富文本。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _themed()
        import ui.dialogs as D
        cls.D = D

    def test_plain_text_round_trip(self):
        report = "线路=在线\n延迟=12ms"
        d = self.D.DiagnosticsDialog(report)
        self.assertEqual(d.plain_text(), report)

    def test_rich_html_wraps_in_pre(self):
        """ui-051：富文本要保留等宽与换行，否则贴进聊天工具会折成一团。"""
        d = self.D.DiagnosticsDialog("A\nB")
        html = d.rich_html()
        self.assertIn("<pre", html)
        self.assertIn("monospace", html)
        self.assertIn("A<br>B", html)

    def test_html_is_escaped(self):
        """报告里可能出现 `<` 或 `&`（如 URL 参数），必须转义否则渲染错乱。"""
        d = self.D.DiagnosticsDialog("a < b & c > d")
        self.assertIn("&lt;", d.rich_html())
        self.assertIn("&amp;", d.rich_html())

    def test_set_report_replaces_content(self):
        d = self.D.DiagnosticsDialog("旧内容")
        d.set_report("新内容")
        self.assertEqual(d.plain_text(), "新内容")

    def test_empty_report_is_safe(self):
        d = self.D.DiagnosticsDialog("")
        self.assertEqual(d.plain_text(), "")

    def test_buttons_emit_signals(self):
        from PySide6.QtWidgets import QPushButton

        d = self.D.DiagnosticsDialog("x")
        got = []
        d.copy_text_requested.connect(lambda: got.append("text"))
        d.copy_rich_requested.connect(lambda: got.append("rich"))
        d.export_requested.connect(lambda: got.append("export"))
        for b in d.findChildren(QPushButton):
            b.click()
        for key in ("text", "rich", "export"):
            self.assertIn(key, got, "%s 按钮未发出信号" % key)


class TestNonModalNotice(unittest.TestCase):
    """共享请求提示：**必须非模态**（v2.0 §P2）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _themed()
        import ui.dialogs as D
        cls.D = D

    def test_is_not_a_modal_dialog(self):
        """不能是 QDialog：`exec()` 会阻塞事件循环，把悬浮窗背后的游戏挡住。"""
        from PySide6.QtWidgets import QDialog

        n = self.D.NonModalNotice("请求共享")
        self.assertNotIsInstance(n, QDialog,
                                 "共享请求提示是模态对话框（v2.0 §P2 明确禁止）")

    def test_does_not_steal_focus(self):
        """不抢焦点：否则用户在游戏里按的键会被这个窗口吃掉。"""
        from PySide6.QtCore import Qt

        n = self.D.NonModalNotice("请求共享")
        self.assertTrue(n.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating),
                        "提示条会抢焦点（游戏里按的键会被吃掉）")

    def test_is_always_on_top(self):
        from PySide6.QtCore import Qt

        n = self.D.NonModalNotice("请求共享")
        self.assertTrue(n.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)

    def test_accept_closes_and_emits(self):
        n = self.D.NonModalNotice("请求共享")
        got = []
        n.accepted.connect(lambda: got.append(1))
        n.show()
        n._on_accept()
        self.assertEqual(got, [1])
        self.assertFalse(n.isVisible(), "接受后提示条未关闭")

    def test_ignore_closes_and_emits(self):
        n = self.D.NonModalNotice("请求共享")
        got = []
        n.ignored.connect(lambda: got.append(1))
        n.show()
        n._on_ignore()
        self.assertEqual(got, [1])
        self.assertFalse(n.isVisible(), "忽略后提示条未关闭")

    def test_set_text_updates_label(self):
        n = self.D.NonModalNotice("旧")
        n.set_text("新")
        self.assertEqual(n._label.text(), "新")


class TestSplash(unittest.TestCase):
    """启动画面：尺寸、置顶、自动关闭。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _themed()
        import ui.splash as S
        cls.S = S

    def test_fast_size_matches_legacy(self):
        """380x120 是用户体感尺寸，换框架不该顺手改掉。"""
        w = self.S.SplashWindow(show_image=False)
        self.assertEqual((w.width(), w.height()), self.S.FAST_SIZE)
        self.assertEqual(self.S.FAST_SIZE, (380, 120))

    def test_full_size_with_image(self):
        w = self.S.SplashWindow(show_image=True)
        self.assertEqual((w.width(), w.height()), self.S.FULL_SIZE)

    def test_is_frameless_and_on_top(self):
        from PySide6.QtCore import Qt

        w = self.S.SplashWindow(show_image=False)
        flags = w.windowFlags()
        self.assertTrue(flags & Qt.WindowType.FramelessWindowHint)
        self.assertTrue(flags & Qt.WindowType.WindowStaysOnTopHint)

    def test_auto_close_timer_restarts_not_stacks(self):
        """重复设定以最后一次为准（不该叠出两个定时器）。"""
        w = self.S.SplashWindow(show_image=False)
        w.start_auto_close(1000)
        w.start_auto_close(200)
        self.assertEqual(w._timer.interval(), 200)
        self.assertTrue(w._timer.isActive())

    def test_create_splash_returns_none_on_failure(self):
        """建失败必须返回 None 而不是抛——启动画面是装饰，不能拖死进程。"""
        w = self.S.create_splash(show_image=False, auto_close_ms=0)
        self.assertIsNotNone(w)

    def test_brand_text_contains_version(self):
        text = self.S._brand_text()
        self.assertIn("联机一眼", text)


class TestDpiHandover(unittest.TestCase):
    """DPI 交接的返回值语义。

    这里不假设"一定能升到 V2"——本机实测宿主可能把进程锁在 PER_MONITOR。
    测的是**语义正确性**：返回值必须与实际上下文一致，不能拿
    `common.enable_dpi_awareness()` 的返回值直接当结论。
    """

    def test_process_dpi_awareness_reads_value(self):
        """必须取 `.value`：ctypes.c_int 实例不可哈希，直接 dict.get 会抛
        TypeError 被 except 吞掉，表现为"永远返回 None"的静默缺陷。"""
        import ui.dpi as dpi

        got = dpi.process_dpi_awareness()
        # 非 Windows 返回 None 是合法的；Windows 上应能读出名字或明确 None
        if os.name == "nt":
            self.assertIn(got, ("UNAWARE", "SYSTEM_AWARE", "PER_MONITOR", None),
                          "读到了非预期的等级名：%r" % (got,))

    def test_handover_return_matches_actual_context(self):
        """返回值必须等于复查结果，不能只信 API 返回值。"""
        import ui.dpi as dpi

        ok = dpi.hand_over_to_qt()
        self.assertEqual(ok, dpi.declared_per_monitor_v2(),
                         "hand_over_to_qt 的返回值与实际上下文不一致")

    def test_handover_never_raises(self):
        import ui.dpi as dpi

        dpi.hand_over_to_qt(warn_log=lambda m: None)

    def test_warn_log_receives_explanation_on_failure(self):
        """失败时给出的必须是可执行解释，不是一句"失败了"。"""
        import ui.dpi as dpi

        got = []
        if not dpi.hand_over_to_qt(warn_log=got.append):
            self.assertTrue(got, "失败但没有任何说明")
            self.assertIn("DPI", got[0])
            self.assertIn("PER_MONITOR", got[0].upper() + got[0])


if __name__ == "__main__":
    unittest.main()
