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
import time
import unittest
from typing import Any
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import Qt as QtGuiQt
from PySide6.QtGui import QTextDocument
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QWidget

from cooppeek.core.constants import DEFAULT_CONFIG
from cooppeek.host.runtime import HostRuntime
from cooppeek.media.windows import WindowInfo
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.invite import make_invite, parse_invite
from cooppeek.protocol.messages import Act, RoomMember
from cooppeek.ui.bootstrap import notify_gui_crash
from cooppeek.ui.dialogs import (
    AboutDialog,
    AccountsDialog,
    LoginDialog,
    QuickJoinDialog,
    ShareInviteToast,
)
from cooppeek.ui.host_console import HostConsoleWindow
from cooppeek.ui.overlay import OverlayWindow
from cooppeek.ui.share_picker import SharePickerDialog
from cooppeek.ui.splash import SplashWindow
from cooppeek.ui.viewer_app import ViewerApp
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.ui.widgets import (
    ChannelRailButton,
    ClientMetricRow,
    IconButton,
    MemberRow,
    PillBadge,
    ShareInviteBanner,
    SourceRow,
    StatusBarMessage,
    ValidationBanner,
    confirm_plain_question,
    plain_label,
    plain_tooltip,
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

    def test_no_raw_qmessagebox_static_helpers_in_ui_package(self) -> None:
        """禁止直接调用 QMessageBox.question/critical/information/warning/about（默认 AutoText）。"""
        ui_dir = pathlib.Path(__file__).resolve().parents[2] / "cooppeek" / "ui"
        forbidden = {"question", "critical", "information", "warning", "about"}
        violations: list[str] = []

        for py_file in sorted(ui_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in forbidden
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "QMessageBox"
                ):
                    violations.append(
                        f"{py_file.name}:{node.lineno} 禁止直接调用 QMessageBox.{node.func.attr}(...)，"
                        "请改用 confirm_plain_question 或显式 setTextFormat(Qt.TextFormat.PlainText)"
                    )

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


def _html_tags_interpreted(text: str, raw_marker: str) -> bool:
    """检查文本是否会触发 Qt 富文本解析并吞掉原始 HTML 标记。"""
    if not QtGuiQt.mightBeRichText(text):
        return False
    doc = QTextDocument()
    doc.setHtml(text)
    return raw_marker not in doc.toPlainText()


def _tooltip_plain_text(tip: str) -> str:
    """将 Qt tooltip 文本还原为实际展示的纯文本，用于校验字面量保留且无双重转义。"""
    if not QtGuiQt.mightBeRichText(tip):
        return tip
    doc = QTextDocument()
    doc.setHtml(tip)
    return doc.toPlainText()


class TestPlainTextTooltipsAndDialogs(unittest.TestCase):
    """回归验证所有动态 tooltip 与 QMessageBox 均以纯文本语义渲染，不解释 HTML 标记。"""

    def test_plain_tooltip_and_confirm_plain_question_helpers(self) -> None:
        self.assertEqual(plain_tooltip(""), "")
        tip = plain_tooltip("<b>INERT</b>\nline2")
        self.assertFalse(_html_tags_interpreted(tip, "<b>INERT</b>"))
        rendered = _tooltip_plain_text(tip)
        self.assertEqual(rendered, "<b>INERT</b>\nline2")
        self.assertNotIn("&lt;", rendered)

        captured: list[QMessageBox] = []

        def _fake_exec(box: QMessageBox) -> int:
            captured.append(box)
            return int(QMessageBox.StandardButton.No)

        with patch.object(QMessageBox, "exec", new=_fake_exec):
            reply = confirm_plain_question(None, "确认操作", "<b>INERT</b>\n" + UNC_MARKER)

        self.assertEqual(reply, QMessageBox.StandardButton.No)
        self.assertEqual(len(captured), 1)
        box = captured[0]
        self.assertEqual(box.icon(), QMessageBox.Icon.Question)
        self.assertEqual(box.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(box.text(), "<b>INERT</b>\n" + UNC_MARKER)
        self.assertEqual(box.standardButton(box.defaultButton()), QMessageBox.StandardButton.No)

    def test_login_dialog_register_tab_tooltip_escapes_html(self) -> None:
        marker = "<b>cooppeek-marker</b>"
        raw_reason = f"{marker} & {UNC_MARKER}"
        dlg = LoginDialog(
            "引导房",
            "127.0.0.1:5700",
            allow_register=False,
            register_reason=raw_reason,
        )
        self.addCleanup(dlg.close)

        tip = dlg._tabs.tabToolTip(1)
        self.assertEqual(tip, plain_tooltip(raw_reason))
        self.assertFalse(_html_tags_interpreted(tip, marker))
        self.assertFalse(_html_tags_interpreted(tip, UNC_MARKER))
        rendered = _tooltip_plain_text(tip)
        self.assertEqual(rendered, raw_reason)
        self.assertNotIn("&lt;", rendered)
        self.assertNotIn("&amp;", rendered)

        # 空白 register_reason 回退到默认中文提示并同样经 plain_tooltip 包装
        default_note = "服务端已关闭自助注册，请联系共享端添加账户"
        dlg_fallback = LoginDialog(
            "引导房",
            "127.0.0.1:5700",
            allow_register=False,
            register_reason="  \r\n\t ",
        )
        self.addCleanup(dlg_fallback.close)
        fallback_tip = dlg_fallback._tabs.tabToolTip(1)
        self.assertEqual(fallback_tip, plain_tooltip(default_note))
        self.assertEqual(_tooltip_plain_text(fallback_tip), default_note)

    def test_all_five_sinks_and_audited_helpers_render_inert_html_literally(self) -> None:
        room_marker = "<b>INERT_ROOM</b>"
        user_marker = "<b>INERT_USER</b>"
        win_marker = "<b>INERT_WINDOW</b>"

        # 1. parse_invite 不剥离合法可打印尖括号，且 ViewerPanelWindow / ChannelRailButton 按纯文本展示
        invite_code = make_invite("127.0.0.1:5700", room_name=room_marker)
        parsed = parse_invite(invite_code)
        self.assertEqual(parsed.room_name, room_marker)

        panel = ViewerPanelWindow()
        self.addCleanup(panel.close)
        snap = ChannelSnapshot(
            name=parsed.room_name,
            addr=parsed.addr,
            status="receiving",
            auth_msg="",
            fps=30.0,
            latency_ms=12.0,
            latency_p50=10.0,
            latency_p95=15.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name=parsed.room_name,
            username=user_marker,
        )
        panel.set_channels([snap], 0)
        rail_btn = panel._rail_buttons[0]
        for tip in (rail_btn.toolTip(), rail_btn._btn.toolTip()):
            self.assertFalse(_html_tags_interpreted(tip, room_marker))
            self.assertIn(room_marker, _tooltip_plain_text(tip))
            self.assertNotIn("&lt;", _tooltip_plain_text(tip))

        # 更新路径（set_state）同样不能触发富文本解析或双重转义
        rail_btn.set_state("connecting", True, tooltip="%s\n%s" % (room_marker, UNC_MARKER))
        for tip in (rail_btn.toolTip(), rail_btn._btn.toolTip()):
            self.assertFalse(_html_tags_interpreted(tip, room_marker))
            self.assertFalse(_html_tags_interpreted(tip, UNC_MARKER))
            self.assertIn(room_marker, _tooltip_plain_text(tip))
            self.assertIn(UNC_MARKER, _tooltip_plain_text(tip))

        # 独立构造 ChannelRailButton 同样安全
        standalone_btn = ChannelRailButton(room_marker, tooltip=room_marker)
        self.addCleanup(standalone_btn.close)
        self.assertFalse(_html_tags_interpreted(standalone_btn.toolTip(), room_marker))
        self.assertFalse(_html_tags_interpreted(standalone_btn._btn.toolTip(), room_marker))

        # 2. 切换账号按钮 tooltip 按纯文本展示用户名
        switch_tip = panel._switch_account_btn.toolTip()
        self.assertFalse(_html_tags_interpreted(switch_tip, user_marker))
        self.assertIn(user_marker, _tooltip_plain_text(switch_tip))

        # 共享源提示 tooltip 按纯文本展示窗口标题
        panel.set_share_state(True, source_label=win_marker, quality_label="1080p 30fps")
        share_tip = panel._share_hint.toolTip()
        self.assertFalse(_html_tags_interpreted(share_tip, win_marker))
        self.assertIn(win_marker, _tooltip_plain_text(share_tip))

        # 3. ViewerApp._on_remove_channel 确认框强制 PlainText 且默认选中 No
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [{"name": room_marker, "addr": "127.0.0.1:5700"}]
        vapp = ViewerApp(cfg, auto_start_channels=False, enable_hotkeys=False)
        self.addCleanup(vapp.shutdown)
        self.addCleanup(vapp.panel.close)
        self.addCleanup(vapp.overlay.close)

        remove_boxes: list[QMessageBox] = []

        def _capture_remove_box(box: QMessageBox) -> int:
            remove_boxes.append(box)
            return int(QMessageBox.StandardButton.No)

        with patch.object(QMessageBox, "exec", new=_capture_remove_box):
            vapp._on_remove_channel(0)
        self.assertEqual(len(remove_boxes), 1)
        self.assertEqual(remove_boxes[0].textFormat(), Qt.TextFormat.PlainText)
        self.assertIn(room_marker, remove_boxes[0].text())
        self.assertEqual(
            remove_boxes[0].standardButton(remove_boxes[0].defaultButton()),
            QMessageBox.StandardButton.No,
        )

        # 4. AccountsDialog._on_delete 确认框强制 PlainText 且保留合法尖括号用户名
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = AccountStore(os.path.join(tmp.name, "accounts.json"))
        ok, reg_msg = store.register(user_marker, "secret123")
        self.assertTrue(ok, reg_msg)
        accounts_dlg = AccountsDialog(store)
        self.addCleanup(accounts_dlg.close)
        accounts_dlg._list.setCurrentRow(0)

        delete_boxes: list[QMessageBox] = []

        def _capture_delete_box(box: QMessageBox) -> int:
            delete_boxes.append(box)
            return int(QMessageBox.StandardButton.No)

        with patch.object(QMessageBox, "exec", new=_capture_delete_box):
            accounts_dlg._on_delete()
        self.assertEqual(len(delete_boxes), 1)
        self.assertEqual(delete_boxes[0].textFormat(), Qt.TextFormat.PlainText)
        self.assertIn(user_marker, delete_boxes[0].text())
        self.assertEqual(
            delete_boxes[0].standardButton(delete_boxes[0].defaultButton()),
            QMessageBox.StandardButton.No,
        )

        # 5. SharePickerDialog._populate_windows / _populate_monitors 按纯文本展示窗口标题
        fake_win = WindowInfo(
            hwnd=12345,
            pid=100,
            title=win_marker,
            process_name=UNC_MARKER,
            rect={"left": 0, "top": 0, "width": 1280, "height": 720},
        )
        picker = SharePickerDialog(
            windows_provider=lambda: [fake_win],
            monitors_provider=lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080}],
            window_thumb_provider=lambda _w: None,
            monitor_thumb_provider=lambda _r: None,
        )
        self.addCleanup(picker.close)
        deadline = time.monotonic() + 2.0
        while picker._win_list.count() == 0 and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        win_item = picker._win_list.item(0)
        assert win_item is not None
        win_tip = win_item.toolTip()
        self.assertFalse(_html_tags_interpreted(win_tip, win_marker))
        self.assertFalse(_html_tags_interpreted(win_tip, UNC_MARKER))
        self.assertIn(win_marker, _tooltip_plain_text(win_tip))
        self.assertIn(UNC_MARKER, _tooltip_plain_text(win_tip))

        # 6. 审计覆盖：IconButton / ClientMetricRow / HostConsoleWindow._net_pill / notify_gui_crash
        icon_btn = IconButton("+", user_marker, tooltip=room_marker)
        self.addCleanup(icon_btn.close)
        self.assertFalse(_html_tags_interpreted(icon_btn.toolTip(), room_marker))
        self.assertIn(room_marker, _tooltip_plain_text(icon_btn.toolTip()))

        crow = ClientMetricRow()
        self.addCleanup(crow.close)
        crow.update_data(
            user_marker,
            "127.0.0.1:5700",
            "1m",
            "500 KB/s",
            "10 MB",
            "正常",
            True,
            tooltip=UNC_MARKER,
            member_id="viewer:1",
        )
        self.assertFalse(_html_tags_interpreted(crow.toolTip(), UNC_MARKER))
        self.assertFalse(_html_tags_interpreted(crow._badge.toolTip(), UNC_MARKER))
        self.assertFalse(_html_tags_interpreted(crow.kick_btn.toolTip(), user_marker))

        host_cfg = copy.deepcopy(DEFAULT_CONFIG)
        host_cfg["host"]["auth"]["enabled"] = False
        rt = HostRuntime(host_cfg, accounts=None)
        self.addCleanup(rt.shutdown)
        console = HostConsoleWindow(rt, monitors=["0: 全部屏幕 (1920x1080)"])
        self.addCleanup(console.close)
        console.set_net_status("异常", "error", tooltip=UNC_MARKER)
        self.assertFalse(_html_tags_interpreted(console._net_pill.toolTip(), UNC_MARKER))
        self.assertIn(UNC_MARKER, _tooltip_plain_text(console._net_pill.toolTip()))

        crash_boxes: list[QMessageBox] = []

        def _capture_crash_box(box: QMessageBox) -> int:
            crash_boxes.append(box)
            return int(QMessageBox.StandardButton.Ok)

        with patch.object(QMessageBox, "exec", new=_capture_crash_box):
            notify_gui_crash("崩溃", UNC_MARKER)
        self.assertEqual(len(crash_boxes), 1)
        self.assertEqual(crash_boxes[0].textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(crash_boxes[0].text(), UNC_MARKER)


if __name__ == "__main__":
    unittest.main()
