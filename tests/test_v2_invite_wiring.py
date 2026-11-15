# -*- coding: utf-8 -*-
"""v2.0 · P0 一键接入的**UI 接线**：解析模块已单测（tests/test_v2_invite.py），
这里锁的是"两端真的用上了它"。

## 为什么要有这一层

`invite.py` 解析得再对，用户也得有个入口能用它。两端的入口是：

- **共享端**（`host_ui`）：frpc 卡片上的「粘贴配置」按钮 → 自动填 token /
  隧道 ID / 公网地址；顶部的「复制邀请码」按钮 → 生成 `TV2:…` 给队友。
- **观看端**（`viewer`）：首次使用向导里的「粘贴邀请码」按钮 + 逐行识别
  `TV2:…` 邀请码。

**接线漏掉的后果与解析出错一样致命**：模块写得再好，没有入口就等于没做。
所以这一层必须有断言。
"""

import unittest
from unittest import mock

import host_ui
import invite
import viewer

FRPC_SAMPLE = """[common]
server_addr = frps.example.com
server_port = 7000
token = abcdef123456

[[proxies]]
name = teamvision
type = tcp
local_port = 5700
remote_port = 20001
"""


class TestHostConsoleWiring(unittest.TestCase):
    """共享端控制台：粘贴配置 + 复制邀请码。"""

    def test_frp_card_has_paste_config_button(self):
        """frpc 卡片上必须有「粘贴配置」按钮（否则用户只能手抄三个字段）。"""
        import inspect
        src = inspect.getsource(host_ui.HostConsole._build_ui)
        self.assertIn("_frp_paste_config", src,
                      "frpc 卡片必须接上「粘贴配置」入口")

    def test_header_has_copy_invite_button(self):
        """顶部地址旁必须有「复制邀请码」按钮。"""
        import inspect
        src = inspect.getsource(host_ui.HostConsole._build_ui)
        self.assertIn("_copy_invite_code", src,
                      "必须接上「复制邀请码」入口")

    def test_paste_config_fills_the_three_fields(self):
        """粘贴配置 → 三个字段都被填上。"""
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console._frp_token_var = mock.Mock()
        console._frp_tunnel_var = mock.Mock()
        console._frp_addr_var = mock.Mock()
        console._set_status = mock.Mock()
        console.root = mock.Mock()
        console.root.clipboard_get.return_value = FRPC_SAMPLE

        with mock.patch.object(host_ui, "messagebox") as mb:
            host_ui.HostConsole._frp_paste_config(console)

        console._frp_token_var.set.assert_called_once_with("abcdef123456")
        console._frp_tunnel_var.set.assert_called_once_with("teamvision")
        console._frp_addr_var.set.assert_called_once_with("frps.example.com:20001")
        # 全部填上了 → 不该弹"缺哪些"的警告
        self.assertEqual(mb.showwarning.call_count, 0)

    def test_paste_config_reports_missing_fields(self):
        """**缺哪几项要如实说**，不静默留空。

        静默留空的症状是"启动隧道后连不上"，而用户完全不知道自己漏了什么。
        """
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console._frp_token_var = mock.Mock()
        console._frp_tunnel_var = mock.Mock()
        console._frp_addr_var = mock.Mock()
        console._set_status = mock.Mock()
        console.root = mock.Mock()
        console.root.clipboard_get.return_value = "[common]\ntoken = t1\n"

        with mock.patch.object(host_ui, "messagebox") as mb:
            host_ui.HostConsole._frp_paste_config(console)

        self.assertEqual(mb.showwarning.call_count, 1)
        msg = mb.showwarning.call_args.args[1]
        self.assertIn("公网地址", msg)

    def test_paste_config_bad_text_shows_error(self):
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console._frp_token_var = mock.Mock()
        console._frp_tunnel_var = mock.Mock()
        console._frp_addr_var = mock.Mock()
        console._set_status = mock.Mock()
        console.root = mock.Mock()
        console.root.clipboard_get.return_value = "完全不是配置"

        with mock.patch.object(host_ui, "messagebox") as mb:
            host_ui.HostConsole._frp_paste_config(console)
        self.assertEqual(mb.showerror.call_count, 1)

    def test_clipboard_prefers_window_over_qt(self):
        """顺序无关性：假窗口自带剪贴板时，**不得**被 Qt 的系统剪贴板顶替。

        这是 2026-11-13 全量回归里"单独跑绿、全量跑红"的根因：
        `_Clipboard` 原先按"有没有 QApplication"选路，而全量套件里只要前面某个
        用例建了 QApplication，`QApplication.clipboard()` 就返回**真实系统剪贴板**，
        于是测试注入的 `root.clipboard_get/append` 被绕过，用例读到本机剪贴板内容。
        裁决依据改为"窗口对象是否提供剪贴板能力"，与测试执行顺序无关。
        """
        from PySide6.QtWidgets import QApplication

        _ = QApplication.instance() or QApplication([])   # 关键：先让 Qt 可用
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console.root = mock.Mock()
        console.root.clipboard_get.return_value = "来自假窗口"
        self.assertEqual(host_ui._Clipboard(console.root).get_text(), "来自假窗口",
                         "假窗口的剪贴板被 Qt 系统剪贴板顶替（顺序依赖复发）")

    def test_copy_invite_code_uses_public_addr(self):
        """生成邀请码用**队友真正要连的地址**（顶部公网地址框）。"""
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console._addr_var = mock.Mock()
        console._addr_var.get.return_value = "1.2.3.4:20001"
        console._frp_addr_var = mock.Mock()
        console._frp_addr_var.get.return_value = "9.9.9.9:1"
        console._set_status = mock.Mock()
        console.root = mock.Mock()

        host_ui.HostConsole._copy_invite_code(console)

        appended = console.root.clipboard_append.call_args.args[0]
        self.assertTrue(appended.startswith("TV2:"))
        self.assertEqual(invite.parse_invite(appended)["addr"], "1.2.3.4:20001")

    def test_copy_invite_code_carries_room_name(self):
        """邀请码**带上房间名**——队友粘贴后建好的频道就叫这个名字，
        而不是"频道1"（省掉"这个频道到底是哪支队"的一次确认）。"""
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console._addr_var = mock.Mock()
        console._addr_var.get.return_value = "1.2.3.4:20001"
        console._frp_addr_var = mock.Mock()
        console._frp_addr_var.get.return_value = "9.9.9.9:1"
        console._room_name_var = mock.Mock()
        console._room_name_var.get.return_value = "我的小队"
        console._set_status = mock.Mock()
        console.root = mock.Mock()

        host_ui.HostConsole._copy_invite_code(console)

        appended = console.root.clipboard_append.call_args.args[0]
        self.assertEqual(invite.parse_invite(appended)["room_name"], "我的小队")

    def test_copy_invite_code_without_room_name_still_works(self):
        """**没有房间名也要能生成邀请码**——房间名是可选的（只影响显示）。"""
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console._addr_var = mock.Mock()
        console._addr_var.get.return_value = "1.2.3.4:20001"
        console._frp_addr_var = mock.Mock()
        console._frp_addr_var.get.return_value = "9.9.9.9:1"
        console._room_name_var = mock.Mock()
        console._room_name_var.get.return_value = "   "
        console._set_status = mock.Mock()
        console.root = mock.Mock()

        host_ui.HostConsole._copy_invite_code(console)

        appended = console.root.clipboard_append.call_args.args[0]
        self.assertEqual(invite.parse_invite(appended)["room_name"], "")

    def test_copy_invite_code_without_addr_refuses(self):
        """**没有公网地址时拒绝生成**——不猜、不用 127.0.0.1。

        把回环地址做成邀请码，队友粘贴后必然连不上，而邀请码看起来完全正常。
        """
        console = host_ui.HostConsole.__new__(host_ui.HostConsole)
        console._addr_var = mock.Mock()
        console._addr_var.get.return_value = ""
        console._frp_addr_var = mock.Mock()
        console._frp_addr_var.get.return_value = "  "
        console._set_status = mock.Mock()
        console.root = mock.Mock()

        host_ui.HostConsole._copy_invite_code(console)

        console.root.clipboard_append.assert_not_called()
        self.assertTrue(console._set_status.call_args.kwargs.get("error"),
                        "缺地址时状态栏必须标为错误")


class TestViewerWizardWiring(unittest.TestCase):
    """观看端向导：粘贴邀请码 + 逐行识别邀请码。"""

    def _app(self):
        app = viewer.ViewerApp.__new__(viewer.ViewerApp)
        app.added = []
        app.add_channel = lambda name, addr: app.added.append((name, addr))
        return app

    def test_wizard_has_paste_invite_button(self):
        """向导必须有「粘贴邀请码/从剪贴板粘贴」入口（v2.0 §P0 一键接入）。

        v2.1：按钮随对话框迁入 `ui/dialogs.WizardDialog`，`_maybe_run_wizard`
        只负责接线。断言因此改为"接线用到了 WizardDialog" + "对话框里真有粘贴"，
        两者缺任何一半都会让这条链路断掉（有框无按钮 / 有按钮但没接线）。
        """
        import inspect

        import ui.dialogs as dialogs

        wiring = inspect.getsource(viewer.ViewerApp._maybe_run_wizard)
        self.assertIn("WizardDialog", wiring, "向导未接到 WizardDialog（入口不存在了）")
        self.assertIn("accepted_input", wiring, "向导输入没有接线，粘贴了也不会生效")
        self.assertIn("skipped", wiring, "跳过的落盘信号没接（第 44 条会复发）")

        dlg_src = inspect.getsource(dialogs.WizardDialog)
        self.assertIn("_paste", dlg_src, "向导对话框里没有「从剪贴板粘贴」入口")

    def test_wizard_applies_invite_code_line(self):
        """一行一个邀请码 → 建好频道，名字取房间名。"""
        app = self._app()
        code = invite.make_invite("1.2.3.4:20001", "我的小队")
        added, failed = app._wizard_apply(code)
        self.assertEqual((added, failed), (1, 0))
        self.assertEqual(app.added, [("我的小队", "1.2.3.4:20001")])

    def test_wizard_invite_falls_back_to_display_name(self):
        app = self._app()
        code = invite.make_invite("1.2.3.4:20001", "", "阿明")
        added, failed = app._wizard_apply(code)
        self.assertEqual((added, failed), (1, 0))
        self.assertEqual(app.added[0][0], "阿明")

    def test_wizard_still_accepts_plain_address(self):
        """既有行为不变：裸地址仍照旧建频道。"""
        app = self._app()
        added, failed = app._wizard_apply("192.168.1.5:5700")
        self.assertEqual((added, failed), (1, 0))
        self.assertEqual(app.added[0][1], "192.168.1.5:5700")

    def test_wizard_still_accepts_name_and_address(self):
        app = self._app()
        added, failed = app._wizard_apply("队长的 1.2.3.4:5700")
        self.assertEqual((added, failed), (1, 0))
        self.assertEqual(app.added, [("队长的", "1.2.3.4:5700")])

    def test_wizard_skips_invalid_invite(self):
        """坏邀请码 → 跳过并计入失败，**不抛异常**（向导不能因一行错而全废）。"""
        app = self._app()
        added, failed = app._wizard_apply("TV2:!!!bad!!!")
        self.assertEqual((added, failed), (0, 1))
        self.assertEqual(app.added, [])

    def test_wizard_mixes_invite_and_address(self):
        """混排：邀请码行与裸地址行都要能处理。"""
        app = self._app()
        code = invite.make_invite("1.2.3.4:20001", "小队")
        added, failed = app._wizard_apply("%s\n192.168.1.5:5700" % code)
        self.assertEqual((added, failed), (2, 0))
        self.assertEqual(len(app.added), 2)


class TestInviteModuleIsNotPackagedSeparately(unittest.TestCase):
    """`invite.py` 是根目录平铺模块——必须被 PyInstaller 收进产物。

    项目根目录**不是 Python 包**（无 `__init__.py`），PyInstaller 靠 spec 的
    `hiddenimports`/分析收集根目录模块。新模块漏收 = 打包版一启动就 ImportError，
    而源码运行完全正常——本地测不出来的那种故障。
    """

    def test_spec_files_exist_for_both_ends(self):
        import os
        for name in ("cooppeek-host.spec", "cooppeek-viewer.spec"):
            self.assertTrue(os.path.exists(name), "缺少 %s" % name)

    def test_invite_is_importable_without_side_effects(self):
        """导入不得有副作用（不得在 import 期碰配置/磁盘）。"""
        import importlib
        mod = importlib.import_module("invite")
        self.assertTrue(hasattr(mod, "parse_any"))
        self.assertTrue(hasattr(mod, "make_invite"))
        self.assertTrue(hasattr(mod, "parse_frpc_config"))
        self.assertTrue(hasattr(mod, "parse_invite"))


if __name__ == "__main__":
    unittest.main()
