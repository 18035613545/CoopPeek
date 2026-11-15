# -*- coding: utf-8 -*-
"""对话框：关于 / 登录 / 首次向导 / 诊断报告 / 共享请求提示。

设计口径（都是既有约束，不是审美偏好）
----------------------------------------
- **共享请求提示必须非模态**（v2.0 §P2）：模态框会挡住悬浮窗背后的游戏画面，
  在游戏里点错就是一次挂机风险。因此那一个用 `NonModalNotice`，其余才用 QDialog。
- **登录框预填上次用户名、并可显示服务端拒绝原因**（README「登录体验」）：
  错误原因来自服务端回包，不能在客户端统一改写成"需要登录"，否则用户分不清
  "密码错"和"注册已关闭"。
- **诊断报告要能复制富文本**（ui-051）：纯文本贴进聊天工具会折成一团。
  Qt 的 QMimeData 直接支持 text/html，比 Tk 时代手拼 CF_HTML 简单得多。
"""
import html as html_mod
import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import ui.tokens as T
import ui.widgets as W

log = logging.getLogger(__name__)


def _dialog_shell(title, parent=None, width=460, height=320):
    """统一对话框外壳：无边框感（不用 QDialog 默认标题栏样式差异）、统一内边距。"""
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(width, height)
    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(T.SP_XL, T.SP_L, T.SP_XL, T.SP_L)
    lay.setSpacing(T.SP_M)
    header = W.make_label(title, "Title")
    lay.addWidget(header)
    return dlg, lay


class AboutDialog(QDialog):
    """关于：版本、链接（可点）、许可提示。

    `copyright_text` / `hotkey_lines` 是观看端需要的两块内容（共享端不用）。
    刻意做成构造参数而不是让调用方去 `layout().insertWidget(i, ...)`：
    按索引插控件依赖本类内部布局的排列（`addSpacing` 也占索引位），
    这里一改顺序调用方就会静默插错位置，且看不出错在哪。
    """

    def __init__(self, app_name="联机一眼 CoopPeek", version="", parent=None,
                 links=None, copyright_text="", hotkey_lines=None):
        super().__init__(parent)
        self.setWindowTitle("关于")
        self.resize(420, 300)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.SP_XL, T.SP_L, T.SP_XL, T.SP_L)
        lay.setSpacing(T.SP_M)

        lay.addWidget(W.make_label(app_name, "Title"))
        lay.addWidget(W.make_label("版本 %s" % (version or "—"), "Secondary"))
        if copyright_text:
            lay.addWidget(W.make_label(copyright_text, "Tiny"))
        lay.addSpacing(T.SP_S)
        lay.addWidget(W.make_label("队友实时画面共享小工具", "Body"))
        lay.addSpacing(T.SP_S)

        for text, url in (links or ()):
            lb = W.LinkLabel(text)
            lb.clicked.connect(lambda u=url: _open_url(u))
            lay.addWidget(lb)

        if hotkey_lines:
            lay.addSpacing(T.SP_S)
            lay.addWidget(W.make_label("全局热键", "Section"))
            for line in hotkey_lines:
                lb = W.make_label(line, "Tiny")
                lb.setWordWrap(True)
                lay.addWidget(lb)

        lay.addStretch(1)
        btns = QHBoxLayout()
        btns.addStretch(1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        btns.addWidget(close)
        lay.addLayout(btns)


class CredentialsDialog(QDialog):
    """登录/注册。

    与旧版行为对齐的要点：
    - 预填上次用户名（`default_user`）
    - 显示服务端具体拒绝原因（`error_text`），不统一改写成"需要登录"
    - 出错后可再次弹出，且不清空已填用户名（用户重输密码即可）
    """

    submitted = Signal(str, str, bool)      # (user, password, is_register)
    cancelled = Signal()

    def __init__(self, channel_name="", error_text="", default_user="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("登录 · %s" % channel_name)
        self.resize(400, 260)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.SP_XL, T.SP_L, T.SP_XL, T.SP_L)
        lay.setSpacing(T.SP_M)

        lay.addWidget(W.make_label("登录 %s" % channel_name, "Title"))
        if error_text:
            err = W.make_label(error_text, "Secondary")
            err.setWordWrap(True)
            err.setStyleSheet("color: %s;" % T.STATUS_ERROR)
            lay.addWidget(err)
        else:
            lay.addWidget(W.make_label("需要账号才能观看", "Secondary"))

        self._user = QLineEdit(default_user)
        self._user.setPlaceholderText("用户名")
        lay.addWidget(self._user)
        self._password = QLineEdit()
        self._password.setPlaceholderText("密码")
        self._password.setEchoMode(QLineEdit.EchoMode.Password)
        self._password.returnPressed.connect(lambda: self._submit(False))
        lay.addWidget(self._password)

        lay.addStretch(1)
        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        row.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self._on_cancel)
        row.addWidget(cancel)
        register = QPushButton("注册并登录")
        register.clicked.connect(lambda: self._submit(True))
        row.addWidget(register)
        login = QPushButton("登录")
        login.setObjectName("Primary")
        login.clicked.connect(lambda: self._submit(False))
        row.addWidget(login)
        lay.addLayout(row)

        self._password.setFocus()

    def _submit(self, is_register):
        self.submitted.emit(self._user.text().strip(), self._password.text(), bool(is_register))

    def _on_cancel(self):
        self.cancelled.emit()
        self.reject()

    def values(self):
        return self._user.text().strip(), self._password.text()


class WizardDialog(QDialog):
    """首次使用向导：粘贴邀请码/地址，或跳过。

    跳过必须**落盘**（第 44 条）：旧版点"跳过"不保存，每次启动都重弹。
    这里把"是否已完成向导"交给调用方落盘，本对话框只负责返回结果。
    """

    accepted_input = Signal(str)     # 粘贴的文本（可能为空）
    skipped = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("首次使用")
        self.resize(480, 340)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.SP_XL, T.SP_L, T.SP_XL, T.SP_L)
        lay.setSpacing(T.SP_M)

        lay.addWidget(W.make_label("连接到队友", "Title"))
        hint = W.make_label(
            "粘贴队友发来的邀请码（TV2:…）或地址（域名:端口），也可以直接填 IP:端口。",
            "Secondary")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        self._text = QTextEdit()
        self._text.setPlaceholderText("TV2:… 或 1.2.3.4:5700")
        self._text.setFixedHeight(96)
        lay.addWidget(self._text)

        lay.addStretch(1)
        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        skip = QPushButton("跳过")
        skip.clicked.connect(self._on_skip)
        row.addWidget(skip)
        row.addStretch(1)
        paste = QPushButton("从剪贴板粘贴")
        paste.clicked.connect(self._paste)
        row.addWidget(paste)
        start = QPushButton("开始使用")
        start.setObjectName("Primary")
        start.clicked.connect(lambda: self._submit())
        row.addWidget(start)
        lay.addLayout(row)

    def _paste(self):
        from PySide6.QtWidgets import QApplication

        text = QApplication.clipboard().text()
        if text:
            self._text.setPlainText(text.strip())

    def _submit(self):
        self.accepted_input.emit(self._text.toPlainText().strip())
        self.accept()

    def _on_skip(self):
        self.skipped.emit()
        self.accept()


class DiagnosticsDialog(QDialog):
    """诊断报告：可复制纯文本 / 富文本 / 导出 zip。"""

    copy_text_requested = Signal()
    copy_rich_requested = Signal()
    export_requested = Signal()

    def __init__(self, report_text="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("一键诊断")
        self.resize(620, 460)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.SP_L, T.SP_L, T.SP_L, T.SP_L)
        lay.setSpacing(T.SP_M)

        lay.addWidget(W.make_label("诊断报告", "Title"))

        self.text = QTextBrowser(self)
        self.text.setStyleSheet(
            "QTextBrowser { background: %s; color: %s; border: none; border-radius: %dpx;"
            " padding: 10px; font-size: %dpx; }"
            % (T.BG_INPUT, T.FG_SECONDARY, T.RADIUS_SM, T.FS_SMALL)
        )
        self.set_report(report_text)
        lay.addWidget(self.text, stretch=1)

        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        b1 = QPushButton("复制报告")
        b1.clicked.connect(self.copy_text_requested.emit)
        row.addWidget(b1)
        b2 = QPushButton("复制富文本")
        b2.clicked.connect(self.copy_rich_requested.emit)
        row.addWidget(b2)
        b3 = QPushButton("导出 zip")
        b3.clicked.connect(self.export_requested.emit)
        row.addWidget(b3)
        row.addStretch(1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addLayout(row)

    def set_report(self, text):
        # 等宽显示：报告里有对齐的键值行
        escaped = html_mod.escape(text or "").replace("\n", "<br>")
        self.text.setHtml(
            "<div style=\"font-family: 'Cascadia Mono', Consolas, monospace;"
            " white-space: pre-wrap;\">%s</div>" % escaped)

    def plain_text(self):
        return self.text.toPlainText()

    def rich_html(self):
        """把纯文本包成带等宽样式的 HTML，供剪贴板富文本使用（ui-051）。"""
        escaped = html_mod.escape(self.text.toPlainText()).replace("\n", "<br>")
        return ("<html><body><pre style=\"font-family: Consolas, monospace; font-size: 11px;"
                "\">%s</pre></body></html>" % escaped)


class NonModalNotice(QWidget):
    """非模态提示条（共享请求等）。

    v2.0 §P2 明确要求非模态：模态会挡住悬浮窗背后的游戏画面。
    用独立置顶小窗而非 QMessageBox，且不抢焦点。
    """

    accepted = Signal()
    ignored = Signal()

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        # 不抢焦点：否则用户在游戏里按的键会被这个窗口吃掉
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(T.SP_M, T.SP_S, T.SP_S, T.SP_S)
        lay.setSpacing(T.SP_S)
        self.setStyleSheet(
            "NonModalNotice { background: %s; border-radius: %dpx; }"
            % (T.BG_RAISED, T.RADIUS_MD))

        self._label = W.make_label(text, "Body")
        self._label.setWordWrap(True)
        lay.addWidget(self._label, stretch=1)

        self._accept_btn = QPushButton("接受")
        self._accept_btn.setObjectName("Primary")
        self._accept_btn.clicked.connect(self._on_accept)
        lay.addWidget(self._accept_btn)

        self._ignore_btn = QPushButton("忽略")
        self._ignore_btn.setObjectName("Ghost")
        self._ignore_btn.clicked.connect(self._on_ignore)
        lay.addWidget(self._ignore_btn)

    def set_text(self, text):
        self._label.setText(text)

    def _on_accept(self):
        self.accepted.emit()
        self.close()

    def _on_ignore(self):
        self.ignored.emit()
        self.close()


def _open_url(url):
    """用系统默认浏览器打开链接；失败只记日志（不让"打开失败"炸掉对话框）。"""
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        if QDesktopServices.openUrl(QUrl(url)):
            return True
    except Exception as e:
        log.info("打开链接失败：%s（%s）", url, e)
    return False
