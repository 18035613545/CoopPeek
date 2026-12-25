# -*- coding: utf-8 -*-
"""QLabel 纯文本模式（Qt.TextFormat.PlainText）静态 AST 守卫与运行时回归测试。

防止不可信用户名、房间名、CP3 邀请码预览、服务端认证错误文案在默认的 AutoText 模式下
被 Qt 解释为富文本（UI 欺骗、布局 DoS 或 Windows UNC SMB 凭据泄露）。
"""

from __future__ import annotations

import ast
import copy
import json
import os
import pathlib
import tempfile
import unittest
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.runtime import HostRuntime
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.invite import make_invite
from cooppeek.protocol.messages import Act, RoomMember
from cooppeek.ui.dialogs import (
    AboutDialog,
    AccountsDialog,
    LoginDialog,
    QuickJoinDialog,
    ShareInviteToast,
)
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import (
    ClientMetricRow,
    MemberRow,
    PillBadge,
    ShareInviteBanner,
    SourceRow,
    StatusBarMessage,
    ValidationBanner,
    plain_label,
)
from cooppeek.viewer.channel import (
    _MAX_AUTH_MSG_LEN,
    _MAX_INVITE_FROM_LEN,
    Channel,
    ChannelSnapshot,
    _clamp_ui_text,
)

MARKER = "<b><i>TEST_HTML</i></b>"
UNC_MARKER = '<img src="\\\\attacker\\share\\leak.png">'


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


def _is_plaintext_call(node: ast.AST) -> bool:
    """判断 AST 节点是否为 `*.setTextFormat(Qt.TextFormat.PlainText)` 调用。"""
    if not isinstance(node, ast.Call):
        return False
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "setTextFormat"):
        return False
    if len(node.args) != 1:
        return False
    return ast.unparse(node.args[0]) == "Qt.TextFormat.PlainText"


def _call_target_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


class TestPlainTextAstGuard(unittest.TestCase):
    """静态 AST 守卫：禁止在 cooppeek/ui/ 中遗漏 PlainText 设置的 QLabel 构造或子类。"""

    def test_no_raw_autotext_qlabel_in_ui_package(self) -> None:
        ui_dir = pathlib.Path(__file__).resolve().parents[2] / "cooppeek" / "ui"
        self.assertTrue(ui_dir.is_dir())

        violations: list[str] = []
        subclasses_checked = 0

        for py_file in sorted(ui_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))

            # 1. 检查所有 QLabel 子类是否在 __init__ 中调用 self.setTextFormat(Qt.TextFormat.PlainText)
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    inherits_qlabel = any(
                        (isinstance(b, ast.Name) and b.id == "QLabel")
                        or (isinstance(b, ast.Attribute) and b.attr == "QLabel")
                        for b in node.bases
                    )
                    if not inherits_qlabel:
                        continue
                    subclasses_checked += 1
                    init_fn = next(
                        (
                            item
                            for item in node.body
                            if isinstance(item, ast.FunctionDef) and item.name == "__init__"
                        ),
                        None,
                    )
                    if init_fn is None or not any(_is_plaintext_call(n) for n in ast.walk(init_fn)):
                        violations.append(
                            f"{py_file.name}:{node.lineno} QLabel 子类 {node.name} 未在 __init__ 设置 PlainText"
                        )

            # 2. 检查所有直接 QLabel(...) 调用：仅允许 widgets.py:plain_label 与独立启动页 splash.py
            for node in tree.body:
                if (
                    isinstance(node, ast.FunctionDef)
                    and py_file.name == "widgets.py"
                    and node.name == "plain_label"
                ):
                    if not any(_is_plaintext_call(n) for n in ast.walk(node)):
                        violations.append(
                            f"{py_file.name}:{node.lineno} plain_label 未调用 setTextFormat(PlainText)"
                        )
                    continue

                if py_file.name == "splash.py":
                    # splash.py 为避免启动期提前拉入 numpy，独立调用 QLabel，但每处都必须紧跟 PlainText
                    qlabel_calls = [
                        n
                        for n in ast.walk(node)
                        if isinstance(n, ast.Call) and _call_target_name(n) == "QLabel"
                    ]
                    pt_calls = [n for n in ast.walk(node) if _is_plaintext_call(n)]
                    if len(pt_calls) < len(qlabel_calls):
                        violations.append(
                            f"{py_file.name} 存在未设置 PlainText 的 QLabel ({len(pt_calls)}/{len(qlabel_calls)})"
                        )
                    continue

                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call) and _call_target_name(sub) == "QLabel":
                        violations.append(
                            f"{py_file.name}:{sub.lineno} 禁止直接调用 QLabel(...)，请改用 plain_label(...)"
                        )

        self.assertGreaterEqual(subclasses_checked, 1, "应至少检测到 PillBadge 子类")
        self.assertEqual(violations, [], "\n".join(violations))


class TestPlainTextRuntimeWidgets(unittest.TestCase):
    """运行时逐一验证所有受影响对话框、面板、悬浮窗与共享端控制台均强制 PlainText。"""

    def _assert_all_qlabels_plain(self, root: QWidget) -> list[QLabel]:
        labels: list[QLabel] = []
        if isinstance(root, QLabel):
            labels.append(root)
        labels.extend(root.findChildren(QLabel))
        self.assertGreater(len(labels), 0, f"{type(root).__name__} 应至少包含一个 QLabel")
        for lbl in labels:
            self.assertEqual(
                lbl.textFormat(),
                Qt.TextFormat.PlainText,
                f"{type(root).__name__} 中存在非 PlainText 的 QLabel: text={lbl.text()!r}",
            )
        return labels

    def test_plain_label_helper_and_pill_badge(self) -> None:
        lbl = plain_label(MARKER, role="mono", word_wrap=True)
        self.addCleanup(lbl.close)
        self.assertEqual(lbl.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(lbl.text(), MARKER)
        self.assertEqual(lbl.property("role"), "mono")
        self.assertTrue(lbl.wordWrap())

        badge = PillBadge(MARKER, tone="error", show_tone_marker=True)
        self.addCleanup(badge.close)
        self.assertEqual(badge.textFormat(), Qt.TextFormat.PlainText)
        self.assertIn(MARKER, badge.text())
        self.assertNotIn("&lt;", badge.text())

    def test_banners_and_rows_enforce_plain_text(self) -> None:
        val = ValidationBanner()
        self.addCleanup(val.close)
        val.show_error(MARKER, announce=False)
        self._assert_all_qlabels_plain(val)
        self.assertIn(MARKER, val.text())

        sbar = StatusBarMessage(MARKER)
        self.addCleanup(sbar.close)
        sbar.set_message(UNC_MARKER, error=True, announce=False)
        self._assert_all_qlabels_plain(sbar)
        self.assertIn(UNC_MARKER, sbar.text())

        srow = SourceRow("viewer:1", MARKER, UNC_MARKER, active=True)
        self.addCleanup(srow.close)
        self._assert_all_qlabels_plain(srow)
        self.assertEqual(srow._title_lbl.text(), MARKER)

        mrow = MemberRow("viewer:2", MARKER, "online", "观看 " + UNC_MARKER)
        self.addCleanup(mrow.close)
        labels = self._assert_all_qlabels_plain(mrow)
        self.assertTrue(any(MARKER in lbl.text() for lbl in labels))

        banner = ShareInviteBanner()
        self.addCleanup(banner.close)
        banner.add_invite("inv:1", MARKER, UNC_MARKER, lambda: None, lambda: None)
        self._assert_all_qlabels_plain(banner)
        self.assertIn(MARKER, banner._body_lbl.text())

        crow = ClientMetricRow()
        self.addCleanup(crow.close)
        crow.update_data(MARKER, "127.0.0.1:5700", "1m", "500 KB/s", "10 MB", UNC_MARKER, True)
        self._assert_all_qlabels_plain(crow)
        self.assertEqual(crow._name.text(), MARKER)
        self.assertEqual(crow._badge.text(), UNC_MARKER)

    def test_dialogs_and_toast_enforce_plain_text(self) -> None:
        login = LoginDialog(MARKER, UNC_MARKER, error_text=MARKER)
        self.addCleanup(login.close)
        labels = self._assert_all_qlabels_plain(login)
        self.assertTrue(any(MARKER in lbl.text() for lbl in labels))
        self.assertIn(MARKER, login._err.text())

        join = QuickJoinDialog()
        self.addCleanup(join.close)
        code = make_invite("127.0.0.1:5700", room_name=MARKER)
        join._input.setText(code)
        self._assert_all_qlabels_plain(join)
        self.assertIn(MARKER, join._preview.text())
        self.assertNotIn("&lt;", join._preview.text())

        toast = ShareInviteToast(MARKER, UNC_MARKER, lambda: None, lambda: None)
        self.addCleanup(toast.close)
        toast_labels = self._assert_all_qlabels_plain(toast)
        self.assertTrue(
            any(MARKER in lbl.text() and UNC_MARKER in lbl.text() for lbl in toast_labels)
        )

        about = AboutDialog(version="3.0.0")
        self.addCleanup(about.close)
        self._assert_all_qlabels_plain(about)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        accounts = AccountsDialog(store)
        self.addCleanup(accounts.close)
        self._assert_all_qlabels_plain(accounts)

    def test_viewer_panel_overlay_host_console_and_splash_enforce_plain_text(self) -> None:
        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        snap = ChannelSnapshot(
            name=MARKER,
            addr="127.0.0.1:5700",
            status="disconnected",
            auth_msg=UNC_MARKER,
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=False,
            codec_name=MARKER,
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name=MARKER,
            member_count=1,
        )
        panel.set_channels([snap], 0)
        panel.set_room(
            MARKER,
            [
                RoomMember(
                    id="viewer:1",
                    name=MARKER,
                    addr="127.0.0.1:5700",
                    sharing=True,
                    watching="local",
                    stale=False,
                )
            ],
            "local",
        )
        panel.set_status(MARKER, error=True)
        panel.add_share_invite("inv:1", MARKER, UNC_MARKER, lambda: None, lambda: None)
        self._assert_all_qlabels_plain(panel)
        self.assertEqual(panel._room_title.text(), MARKER)
        self.assertEqual(panel._chan_title.text(), MARKER)
        self.assertIn(UNC_MARKER, panel._badge_status.text())
        self.assertEqual(panel._badge_codec.text(), MARKER)

        overlay = OverlayWindow(title=MARKER)
        self.addCleanup(overlay.close)
        overlay.update_status(MARKER, UNC_MARKER, warn=True)
        self._assert_all_qlabels_plain(overlay)
        self.assertEqual(overlay.status_label.text(), MARKER)
        self.assertEqual(overlay.codec_badge.text(), UNC_MARKER)

        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        console = HostConsoleWindow(rt, monitors=["0: 全部屏幕 (1920x1080)"])
        self.addCleanup(console.close)
        console.set_server_status(MARKER, "error")
        console.set_clients([(MARKER, "127.0.0.1", "1m", "500 KB/s", "10 MB", UNC_MARKER, True)])
        console.set_status(MARKER, error=True)
        self._assert_all_qlabels_plain(console)

        splash = SplashWindow(subtitle=MARKER)
        self.addCleanup(splash.close)
        self._assert_all_qlabels_plain(splash)
        self.assertEqual(splash._status.text(), MARKER)


class TestChannelUiTextClamping(unittest.TestCase):
    """验证 Channel 对服务端 AUTH_RESULT.msg 与 SHARE_INVITE.from 的长度保护。"""

    def test_clamp_preserves_literal_html_and_bounds_length(self) -> None:
        self.assertEqual(_clamp_ui_text(MARKER, _MAX_AUTH_MSG_LEN), MARKER)
        self.assertEqual(_clamp_ui_text("line1\r\nline2", _MAX_AUTH_MSG_LEN), "line1  line2")
        self.assertEqual(_clamp_ui_text("   ", _MAX_AUTH_MSG_LEN, default="fallback"), "fallback")

        long_auth = "A" * (_MAX_AUTH_MSG_LEN + 100)
        clamped_auth = _clamp_ui_text(long_auth, _MAX_AUTH_MSG_LEN)
        self.assertEqual(len(clamped_auth), _MAX_AUTH_MSG_LEN)
        self.assertTrue(clamped_auth.endswith("…"))

        long_from = "B" * (_MAX_INVITE_FROM_LEN + 50)
        clamped_from = _clamp_ui_text(long_from, _MAX_INVITE_FROM_LEN)
        self.assertEqual(len(clamped_from), _MAX_INVITE_FROM_LEN)
        self.assertTrue(clamped_from.endswith("…"))

    def test_handle_ctrl_share_invite_clamps_oversized_requester(self) -> None:
        received: list[str] = []

        class _FakeOwner:
            cfg = copy.deepcopy(DEFAULT_CONFIG)

            def post_ui(self, fn: Any) -> None:
                fn()

            def ask_share_invite(self, _ch: Any, requester: str) -> None:
                received.append(requester)

        owner = _FakeOwner()
        ch_short = Channel(
            "主房",
            "127.0.0.1:5700",
            owner=owner,  # type: ignore[arg-type]
            auto_start=False,
        )
        # 短标记原样保留
        payload_short = json.dumps({"action": Act.SHARE_INVITE.value, "from": MARKER}).encode(
            "utf-8"
        )
        ch_short._handle_ctrl(payload_short)
        # 超长用户名被安全截断（换独立频道避免触发单频道冷却）
        ch_long = Channel(
            "副房",
            "127.0.0.1:5701",
            owner=owner,  # type: ignore[arg-type]
            auto_start=False,
        )
        payload_long = json.dumps({"action": Act.SHARE_INVITE.value, "from": "X" * 200}).encode(
            "utf-8"
        )
        ch_long._handle_ctrl(payload_long)

        self.assertEqual(received[0], MARKER)
        self.assertEqual(len(received[1]), _MAX_INVITE_FROM_LEN)
        self.assertTrue(received[1].endswith("…"))


if __name__ == "__main__":
    unittest.main()
