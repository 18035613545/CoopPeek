# -*- coding: utf-8 -*-
"""共享端控制台：业务接线层（v2.1 起 UI 在 `ui/host/console.py`）。

这个文件现在是什么
------------------
**只有业务**：读配置、写配置、起停 frpc、更新账户表、导出诊断包、采集校验。
界面本身（侧栏 / 分页 / 卡片 / 日志区 / 状态行）全部在
`ui.host.console.HostConsole`——它不认识 `runtime`，只提供 `set_*` 与信号。

为什么保留 `HostConsole` 这个类名与全部方法名
---------------------------------------------
`host.py` 按 `host_ui.HostConsole(runtime)` + `gui.run()` 调用，多份测试按名绑定
`_region_text` / `_copy_invite_code` / `_frp_paste_config` / `_on_export_diag` /
`_save_room_name` / `_open_accounts` / `_show_update_hint` 等业务方法。
v2.1 迁移的口径是**只换表示层**，业务方法名与语义一个不动。

Tk 形态的兼容层（`_Var` / `_ButtonSlot`）
----------------------------------------
旧业务代码是按 Tk 写法写的：`self._fps_var.get()`、`self._update_btn.pack()`。
这些调用本身不是"Tk 依赖"，而是**取值/显隐**两种意图。为了不改 1400 行业务逻辑、
也不改测试的绑定面，这里把它们收成两个极薄适配器：

- `_Var`：把一个 Qt 控件包装出 `get()` / `set()`（QLineEdit / QComboBox / QCheckBox）。
- `_ButtonSlot`：把一个 QPushButton 包装出 `pack()` / `pack_forget()`。

这不是"为了兼容而兼容"——真正的收益是业务方法保持在"读一个值、写一个值"的
抽象层，将来换任何控件都只改适配器，不动业务。

线程约束
--------
Qt 控件只能主线程操作。`_on_export_diag` / `_frp_start` / `_frp_stop` 的工作线程
一律经 `_post_ui` 回主线程，由 `QTimer` 排空。
"""
import copy
import logging
import os
import queue
import threading
import time

import mss
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

import diag
import invite
import logger as logger_mod
import ui.tokens as T
import ui.viewer.app as ui_app
import ui.widgets as W
import update_check
from common import (
    APP_NAME,
    APP_VERSION,
    DEFAULT_CONFIG,
    # net-051（v2.5）：反馈的过期门槛（与共享端 ABR 判据同源）
    FB_MAX_AGE_S,
    REGISTER_POLICIES,
    data_dir,
    register_policy,
    safe_int,
    save_config,
)

#: ui-007：监听地址非法值兜底——与 DEFAULT_CONFIG/配置迁移/界面文案同源，避免漂移
DEFAULT_LISTEN_HOST = DEFAULT_CONFIG["host"]["listen_host"]

log = logger_mod.get_logger()

#: 注册策略 → 界面文案（顺序即下拉框顺序，首项为默认）
REGISTER_LABELS = {
    "open": "开放（任何客户端可自助注册）",
    "bootstrap": "仅首个账户可注册",
    "closed": "关闭（须由共享端添加）",
}
REGISTER_LABEL_TO_KEY = {label: key for key, label in REGISTER_LABELS.items()}


# --------------------------------------------------------------------------
# Tk 形态适配器（见模块文档"Tk 形态的兼容层"）
# --------------------------------------------------------------------------

class _Var:
    """把 Qt 控件包装出 Tk 变量的 `get()` / `set()` 两个方法。

    为什么要这一层：业务方法里写的是 `self._fps_var.get().strip()`——表达的是
    "读当前输入框里的文本"，与 Tk 无关。改成 `self._fps_edit.text()` 会让同一份
    业务代码散落十几种控件读写方式，反而更难读。
    """

    __slots__ = ("_w",)

    def __init__(self, widget):
        self._w = widget

    def get(self):
        if isinstance(self._w, QLineEdit):
            return self._w.text()
        if isinstance(self._w, QComboBox):
            return self._w.currentText()
        if isinstance(self._w, QCheckBox):
            return self._w.isChecked()
        return ""

    def set(self, value):
        if isinstance(self._w, QLineEdit):
            self._w.setText("" if value is None else str(value))
        elif isinstance(self._w, QComboBox):
            self._w.setCurrentText(str(value))
        elif isinstance(self._w, QCheckBox):
            self._w.setChecked(bool(value))


class _ButtonSlot:
    """把 QPushButton 包装出 `pack()` / `pack_forget()`（显 / 隐）。

    旧业务代码用 `self._update_btn.pack()` 表达"显示这个按钮"，
    用 `pack_forget()` 表达"收起"。语义只有这两个，不涉及布局顺序
    （按钮在 `ui/host/console.py` 里已经排好位）。
    """

    __slots__ = ("_w",)

    def __init__(self, widget):
        self._w = widget

    def pack(self, **_kw):
        self._w.setVisible(True)

    def pack_forget(self):
        self._w.setVisible(False)


class _MessageBox:
    """`tkinter.messagebox` 的同名方法替身（`parent=` 参数照旧接受）。

    保留模块级名字 `messagebox` 是刻意的：多份测试用
    `mock.patch.object(host_ui, "messagebox")` 拦截弹窗，改名会让它们全部失效。
    """

    @staticmethod
    def _parent(parent):
        return parent if parent is not None else None

    def showinfo(self, title, message, parent=None, **_kw):
        QMessageBox.information(self._parent(parent), str(title), str(message))

    def showwarning(self, title, message, parent=None, **_kw):
        QMessageBox.warning(self._parent(parent), str(title), str(message))

    def showerror(self, title, message, parent=None, **_kw):
        QMessageBox.critical(self._parent(parent), str(title), str(message))

    def askyesno(self, title, message, parent=None, **_kw):
        ret = QMessageBox.question(
            self._parent(parent), str(title), str(message),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        return ret == QMessageBox.StandardButton.Yes


class _SimpleDialog:
    """`tkinter.simpledialog` 的替身：只实现 `askstring`（账户管理用到）。"""

    def askstring(self, title, prompt, show=None, parent=None, **_kw):
        if show:
            text, ok = QInputDialog.getText(
                parent, str(title), str(prompt), QLineEdit.EchoMode.Password)
        else:
            text, ok = QInputDialog.getText(parent, str(title), str(prompt))
        return text if ok else None


messagebox = _MessageBox()
simpledialog = _SimpleDialog()


class _Clipboard:
    """剪贴板访问器：优先用**窗口对象自己的**剪贴板，其次才退回 Qt。

    裁决依据为什么是"窗口有没有剪贴板方法"而不是"有没有 QApplication"：
    后者取决于**测试执行顺序**——全量套件里只要前面某个用例建了 QApplication，
    `QApplication.clipboard()` 就会返回真实的系统剪贴板，于是测试注入的假窗口
    （`root.clipboard_get/append`）被绕过，读到的是本机剪贴板内容。
    那正是本次全量回归里"单独跑绿、全量跑红"的根因。
    """

    def __init__(self, win):
        self._win = win

    def _window_has(self, name):
        return callable(getattr(self._win, name, None))

    def _qt(self):
        # 只有窗口**没有**剪贴板能力时才用 Qt（真实运行时 `_win()` 是 QWidget，
        # 它当然没有 clipboard_get，于是走这里）。
        if self._window_has("clipboard_get") or self._window_has("clipboard_append"):
            return None
        try:
            return QApplication.clipboard()
        except Exception:
            return None

    def get_text(self):
        clip = self._qt()
        if clip is not None:
            return clip.text() or ""
        try:
            return self._win.clipboard_get() or ""
        except Exception as e:
            raise RuntimeError("读取剪贴板失败：%s" % e) from e

    def set_text(self, text):
        clip = self._qt()
        if clip is not None:
            clip.setText(text)
            return
        self._win.clipboard_clear()
        self._win.clipboard_append(text)


class _LogQueueHandler(logging.Handler):
    """把日志记录放入队列，由 GUI 主线程轮询显示（线程安全，避免跨线程操作控件）。"""

    def __init__(self):
        super().__init__()
        # ui-017：队列有界（UI 退出/卡顿时丢弃最旧日志，不再无限堆积）
        self.queue = queue.Queue(maxsize=2000)
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

    def emit(self, record):
        try:
            self.queue.put_nowait(self.format(record))
        except Exception:
            pass


def list_monitor_rects():
    """枚举本机显示器矩形（mss 语义），返回 [{"left","top","width","height"}, ...]。

    索引 0 是"全部屏幕"的并集，1..N 为各物理显示器。枚举失败返回 []（调用方按
    "无法校验"处理，绝不因此拦住用户设置）。
    """
    rects = []
    try:
        with mss.MSS() as sct:
            for m in sct.monitors:
                rects.append({"left": int(m["left"]), "top": int(m["top"]),
                              "width": int(m["width"]), "height": int(m["height"])})
    except Exception as e:
        log.warning("枚举显示器矩形失败: %s", e)
    return rects


def _monitor_labels(rects):
    """把显示器矩形列表转成下拉框标签（索引 0 为"全部屏幕"）。"""
    if not rects:
        return ["1: 主显示器"]
    return ["%d: %s (%dx%d)" % (i, "全部屏幕" if i == 0 else "显示器 %d" % i,
                               m["width"], m["height"])
            for i, m in enumerate(rects)]


class _AccountsDialog(QDialog):
    """账户管理窗（B3）：本地列表 / 添加 / 删除 / 改密，不动协议与注册策略。

    数据来自共享端进程内的 AccountManager（与观看端注册同一份 accounts.json），
    因此 closed/bootstrap 策略下也能加账户；PBKDF2 在本地一次性计算（约 0.2s）。

    ui-005 的同款约束在这里靠"构造前先查单例"实现（见 `HostConsole._open_accounts`）：
    连点会叠多个窗口，旧窗列表陈旧、两边操作互相覆盖。
    """

    def __init__(self, accounts, is_bootstrap, parent=None):
        super().__init__(parent)
        self.setWindowTitle("账户管理")
        self.resize(520, 380)
        self._accounts = accounts
        self._is_bootstrap = is_bootstrap

        lay = QVBoxLayout(self)
        lay.setContentsMargins(T.SP_L, T.SP_L, T.SP_L, T.SP_L)
        lay.setSpacing(T.SP_S)

        self._table = QTableWidget(0, 3, self)
        self._table.setHorizontalHeaderLabels(["用户名", "注册时间", "最近登录"])
        self._table.setColumnWidth(0, 160)
        self._table.setColumnWidth(1, 150)
        self._table.setColumnWidth(2, 150)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        lay.addWidget(self._table, stretch=1)

        self._hint = W.make_label("", "Tiny")
        lay.addWidget(self._hint)

        btns = QHBoxLayout()
        btns.setSpacing(T.SP_S)
        for text, fn in (("添加", self._add), ("删除", self._del),
                         ("改密", self._chg_password)):
            b = QPushButton(text, self)
            b.clicked.connect(fn)
            btns.addWidget(b)
        btns.addStretch(1)
        close = QPushButton("关闭", self)
        close.clicked.connect(self.accept)
        btns.addWidget(close)
        lay.addLayout(btns)

        self._refresh()

    def _refresh(self):
        """重读账户表。

        ui-045：整段包异常——`list_users` 的 `rows.sort(key=(created, user))` 对手改的
        `"created": 12345` 抛 TypeError，旧实现会让面板永久空白，而在 windowed 打包下
        连 stderr 都没有。这里兜住并在窗口内提示。
        """
        try:
            rows = self._accounts.list_users()
        except Exception as e:
            log.warning("账户列表刷新失败: %s", e, exc_info=True)
            self._hint.setText("读取账户表失败：%s（详见日志）" % e)
            return []
        self._table.setRowCount(0)
        for user, created, last in rows:
            r = self._table.rowCount()
            self._table.insertRow(r)
            self._table.setItem(r, 0, QTableWidgetItem(str(user)))
            self._table.setItem(r, 1, QTableWidgetItem(str(created or "-")))
            self._table.setItem(r, 2, QTableWidgetItem(str(last or "-")))
        if not rows:
            self._hint.setText("（无账户；准入开启时观看端将无法登录）")
        else:
            # ui-016：加回账户后必须擦掉"无账户"提示——旧实现只写不擦，
            # 提示与列表相互矛盾。
            self._hint.setText("")
        return rows

    def _selected(self):
        r = self._table.currentRow()
        if r < 0:
            messagebox.showwarning("账户管理", "请先在列表中选择一个账户", parent=self)
            return None
        item = self._table.item(r, 0)
        return item.text() if item is not None else None

    def _add(self):
        user = simpledialog.askstring("添加账户", "用户名：", parent=self)
        if not user:
            return
        pw = simpledialog.askstring("添加账户", "密码：", show="*", parent=self)
        if not pw:
            return
        pw2 = simpledialog.askstring("添加账户", "再次输入密码确认：", show="*", parent=self)
        if pw2 is None:
            return
        if pw != pw2:
            messagebox.showerror("添加账户", "两次输入的密码不一致", parent=self)
            return
        ok, msg = self._accounts.register(user.strip(), pw)
        (messagebox.showinfo if ok else messagebox.showerror)("添加账户", msg, parent=self)
        self._refresh()

    def _del(self):
        user = self._selected()
        if user is None:
            return
        if self._accounts.count() <= 1:
            # 防自锁：删掉唯一账户后若准入开着，没人能再登录。
            # auth-010：bootstrap 策略下旧实现会静默重开"任意人可注册"窗口，
            # 现在删除不再重开窗口，文案补一句说明。
            extra = ""
            if self._is_bootstrap:
                extra = "\n（bootstrap 策略下自助注册窗口不会重开，之后需在共享端添加账户）"
            if not messagebox.askyesno(
                    "删除账户",
                    "这是当前唯一账户。删除后若「账户准入」开启，"
                    "所有观看端都将无法登录。确定删除？%s" % extra, parent=self):
                return
            if not messagebox.askyesno(
                    "删除账户", "再次确认：真的要删除账户 %s 吗？" % user, parent=self):
                return
        elif not messagebox.askyesno("删除账户", "确定删除账户 %s？" % user, parent=self):
            return
        ok, msg = self._accounts.remove(user)
        (messagebox.showinfo if ok else messagebox.showerror)("删除账户", msg, parent=self)
        self._refresh()

    def _chg_password(self):
        user = self._selected()
        if user is None:
            return
        pw = simpledialog.askstring("修改密码", "为 %s 设置新密码：" % user,
                                    show="*", parent=self)
        if not pw:
            return
        pw2 = simpledialog.askstring("修改密码", "再次输入新密码确认：", show="*", parent=self)
        if pw2 is None:
            return
        if pw != pw2:
            messagebox.showerror("修改密码", "两次输入的密码不一致", parent=self)
            return
        ok, msg = self._accounts.set_password(user, pw)
        (messagebox.showinfo if ok else messagebox.showerror)("修改密码", msg, parent=self)
        self._refresh()


class HostConsole:
    """共享端控制台：业务接线（界面在 `ui.host.console.HostConsole`）。"""

    #: 日志区最大保留行数（第 58 条）：超出从顶部删除，避免多小时会话内存无上限增长
    _MAX_LOG_LINES = 2000

    def __init__(self, runtime):
        self.runtime = runtime
        self.monitor_rects = list_monitor_rects()
        self.monitors = _monitor_labels(self.monitor_rects)

        # QApplication 必须先于任何控件存在（Qt 只允许一个实例，重复创建会崩在 C++ 层）
        self._qapp = ui_app.ensure_app()

        self._build_ui()

        # 日志转发：把全局 logger 输出接入日志区（线程安全队列 + 主线程轮询）
        # ui-017：先摘掉可能残留的同类 handler（二次构造面板会双份挂载 → 重复行）
        _root_logger = logging.getLogger(logger_mod.LOGGER_NAME)
        for _h in list(_root_logger.handlers):
            if isinstance(_h, _LogQueueHandler):
                _root_logger.removeHandler(_h)
        self._log_handler = _LogQueueHandler()
        _root_logger.addHandler(self._log_handler)

        # 第 37 条的同款约束：轮询链只有一条，别在别处再排一次
        self._log_timer = QTimer()
        self._log_timer.setInterval(250)
        self._log_timer.timeout.connect(self._drain_log)
        self._log_timer.start()

        self._poll_timer = QTimer()
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()
        self._poll()

        # B4（实现方案 §6）：启动后台查一次更新，仅写状态栏，失败静默
        # role="host"：判定的是"共享端这一端"有没有更新的安装包（拆包后两端分别
        # 发版，按标签判定会让另一端永远收不到提示）。
        update_check.start_background_check(
            getattr(self.runtime, "cfg", None), self._show_update_hint, role="host")

    # ---------- 界面搭建与接线 ----------

    def _build_ui(self):
        """构建 Qt 控制台并把每个信号的业务落点接上。

        这里必须出现 `_frp_paste_config` 与 `_copy_invite_code` 两个名字：迁移前
        它们是 `_build_ui` 里的按钮回调，测试按"名字出现在源码里"锁接线
        （`test_v2_invite_wiring`），改到别处会让那道门失去意义。
        """
        import ui.host.console as ui_console

        self.console = ui_console.HostConsole(monitors=self.monitors)
        self.console.setWindowTitle("%s v%s · 共享端控制台" % (APP_NAME, APP_VERSION))

        # ---- Tk 形态适配器：业务方法按旧写法取值/显隐 ----
        self._addr_var = _Var(self.console._addr_var_label)
        self._room_name_var = _Var(self.console._room_name_edit)
        self._frp_auto_var = _Var(self.console._frp_auto_var)
        self._frp_token_var = _Var(self.console._frp_token_edit)
        self._frp_tunnel_var = _Var(self.console._frp_tunnel_edit)
        self._frp_addr_var = _Var(self.console._frp_addr_edit)
        self._listen_var = _Var(self.console._listen_edit)
        self._reg_var = _Var(self.console._reg_combo)
        self._fps_var = _Var(self.console._fps_edit)
        self._quality_var = _Var(self.console._quality_edit)
        self._scale_var = _Var(self.console._scale_edit)
        self._adaptive_var = _Var(self.console._adaptive_var)
        self._auth_var = _Var(self.console._auth_var)
        self._update_check_var = _Var(self.console._update_check_var)
        self._monitor_var = _Var(self.console._monitor_combo)
        self._region_var = _Var(self.console._region_edit)
        self._backend_var = _Var(self.console._backend_combo)
        self._update_btn = _ButtonSlot(self.console._update_btn)

        # 窗口关闭按钮也要走 _on_quit（摘 handler / 停定时器 / 收尾）
        self.console.quit_requested.connect(self._on_quit)

        # 各分页的"应用"按钮发的是取值快照，本层业务方法自己读一遍控件——
        # 两种口径得到的是同一批值，保留业务方法原签名比改它更安全。
        self.console.transport_apply_requested.connect(lambda _v: self._trans_save())
        self.console.capture_apply_requested.connect(lambda _v: self._capture_save())
        self.console.tunnel_start_requested.connect(self._frp_start)
        self.console.tunnel_stop_requested.connect(self._frp_stop)
        self.console.tunnel_paste_requested.connect(self._frp_paste_config)
        self.console.invite_copy_requested.connect(self._copy_invite_code)
        self.console.export_diag_requested.connect(self._on_export_diag)
        self.console.accounts_requested.connect(self._open_accounts)
        self.console.room_name_saved.connect(lambda _name: self._save_room_name())
        self.console.update_check_toggled.connect(lambda _on: self._update_check_toggle())
        self.console.update_click_requested.connect(self._on_update_click)

        self._update_url = None
        self._update_hint = ""
        self._diag_exporting = False
        self._accounts_win = None

        self._load_into_widgets()

    def _load_into_widgets(self):
        """把配置灌进控件（新控制台是纯视图，不自带初值）。

        旧版在 `_build_ui` 里边建控件边读配置；这里集中一次。兜底值必须与
        `DEFAULT_CONFIG` 同源——D-12：旧写法 fps 兜底 60（默认 30）、auth 兜底
        False（默认 True），用户点一次"应用"就把这两个错值固化写回配置。

        **灌值期间必须屏蔽信号**：`QCheckBox.setChecked()` 与 `QComboBox`
        都会发 `toggled` / `currentIndexChanged`，而这两个信号已经接到
        `_update_check_toggle` / 业务回调上。不屏蔽的后果不是崩溃而是**多一次
        外连**——配置里 `update_check.enabled` 为真时，初始化就会误触发一次
        `start_background_check`（向 GitHub 发请求），而用户什么都没点。
        """
        widgets = (self.console, self.console._update_check_var,
                   self.console._adaptive_var, self.console._auth_var,
                   self.console._frp_auto_var, self.console._reg_combo,
                   self.console._monitor_combo, self.console._backend_combo)
        for w in widgets:
            w.blockSignals(True)
        try:
            self._do_load_into_widgets()
        finally:
            for w in widgets:
                w.blockSignals(False)

    def _do_load_into_widgets(self):
        frp = self._frp_cfg()
        self._addr_var.set(frp.get("public_addr", ""))
        self._room_name_var.set(self._host_cfg().get("room_name", ""))
        self._frp_auto_var.set(bool(frp.get("auto_start", False)))
        self._frp_token_var.set(frp.get("token", ""))
        self._frp_tunnel_var.set(frp.get("tunnel_ids", ""))
        self._frp_addr_var.set(frp.get("public_addr", ""))

        host_cfg = self._host_cfg()
        _DEF_HOST = DEFAULT_CONFIG["host"]
        self._fps_var.set(host_cfg.get("fps", _DEF_HOST.get("fps", 30)))
        self._quality_var.set(host_cfg.get("jpeg_quality", _DEF_HOST.get("jpeg_quality", 80)))
        self._scale_var.set(host_cfg.get("scale", _DEF_HOST.get("scale", 1.0)))
        self._adaptive_var.set(bool(self._section(host_cfg, "perf").get("adaptive", True)))
        # auth-022 同族：安全开关的兜底取向 fail-closed（与 host._do_auth 一致）
        self._auth_var.set(bool(self._section(host_cfg, "auth").get("enabled", True)))

        # ui-007：非法值兜底必须先与 DEFAULT_CONFIG / 配置迁移 / 界面文案一致——
        # 旧实现回退 "0.0.0.0"，用户一点"应用"就把全网卡监听固化进配置，
        # 与"默认只监听本机"的安全口径相反。
        raw_listen = host_cfg.get("listen_host")
        if not isinstance(raw_listen, str) or not raw_listen.strip():
            raw_listen = DEFAULT_LISTEN_HOST
        self._listen_var.set(raw_listen.strip())

        self.console._reg_combo.clear()
        self.console._reg_combo.addItems([REGISTER_LABELS[k] for k in REGISTER_POLICIES])
        self._reg_var.set(REGISTER_LABELS[register_policy(self._section(host_cfg, "auth"))])

        uc = self._runtime_section("update_check")
        self._update_check_var.set(bool(uc.get("enabled", False)))

        cap = self._host_cfg().get("capture")
        cap = cap if isinstance(cap, dict) else {}
        self.console._monitor_combo.clear()
        self.console._monitor_combo.addItems(self.monitors or ["1: 主显示器"])
        # ui-030：`"monitor": "1"` 这类字符串配置真实存在（share.py 当年就是为它改用
        # safe_int 的）。旧写法把原值直接传给 `_monitor_label`，其中
        # `s.startswith("%d:" % idx)` 对字符串抛 TypeError → __init__ 无兜底 →
        # host.py 的 main 捕获后 gui=None，而 spec 是 console=False，回退分支不留任何
        # 窗口："双击 exe 之后完全没有界面、进程在后台静默跑"。
        self._monitor_var.set(self._monitor_label(
            safe_int(cap.get("monitor", 1), 1, lo=1, warn=False)))
        self._region_var.set(self._region_text(cap.get("region")))
        self._backend_var.set(cap.get("backend", "mss"))

    def _runtime_section(self, name):
        """安全取 runtime.cfg 的顶层子节；非 dict 返回空 dict。"""
        cfg = getattr(self.runtime, "cfg", None)
        value = cfg.get(name) if isinstance(cfg, dict) else None
        return value if isinstance(value, dict) else {}

    # ---------- 更新提示 ----------

    def _show_update_hint(self, msg):
        """更新检查线程回包 → 主线程显隐按钮。

        ui-019：与其余跨线程回调统一走 `_post_ui` 收口——旧实现直接
        `root.after` 从更新检查线程投递，退出瞬间可能撞正在销毁的解释器。
        """
        self._post_ui(lambda: self._apply_update_hint(msg))

    def _apply_update_hint(self, msg):
        """第 9 轮：记下页面地址、显示「前往下载」按钮，状态栏只放"有新版"一句。

        状态栏是单行、右侧已被公网地址占着，整段提示（含 URL）会把它挤到看不见；
        地址交给按钮。msg 为空 = 收起按钮（例如取消勾选时）。
        """
        self._update_hint = msg or ""
        self._update_url = update_check.extract_url(self._update_hint)
        try:
            if self._update_hint:
                self._update_btn.pack(side="left", padx=(10, 0))
            else:
                self._update_btn.pack_forget()
        except Exception as e:
            log.debug("更新按钮显隐失败：%s", e)
        if self._update_hint:
            self._set_status(update_check.hint_headline(self._update_hint))

    def _on_update_click(self):
        """打开 release 页面；浏览器拉不起来时把地址复制到剪贴板并说明（不让按钮点空）。"""
        url = self._update_url or update_check.release_url()
        if update_check.open_url(url):
            return
        try:
            self._clip().set_text(url)
            self._set_status("无法自动打开浏览器，下载地址已复制到剪贴板", error=True)
        except Exception as e:
            log.info("复制更新地址失败：%s", e)
            self._set_status("无法打开浏览器，请手动访问 %s" % url, error=True)

    # ---------- 配置读取 ----------

    @staticmethod
    def _section(host_cfg, name):
        """取 host 配置里的子节；非 dict（手改成标量）时返回空 dict。

        ui-006：旧写法 `host_cfg.get("perf", {}).get(...)` 在 `"perf": 1` 时抛
        AttributeError → GUI 构造失败静默回落命令行模式、设置不保存、面板冻结。
        所有子节读取经此收口。
        """
        value = host_cfg.get(name) if isinstance(host_cfg, dict) else None
        return value if isinstance(value, dict) else {}

    def _host_cfg(self):
        """安全取 host 配置对象（C10）。

        `self.runtime.cfg["host"].get(...)` 在 host 被手改成非对象时抛 AttributeError，
        `HostConsole.__init__` 失败 → `host.main()` 捕获后**静默回退命令行模式**，
        用户看到的是"双击 exe 没有界面/没有反应"，真实原因却是配置格式。
        """
        cfg = getattr(self.runtime, "cfg", None)
        host = cfg.get("host") if isinstance(cfg, dict) else None
        return host if isinstance(host, dict) else {}

    def _frp_cfg(self):
        """安全取 host.frp 配置对象，必要时就地补一个空对象（C10）。"""
        host = self._host_cfg()
        frp = host.get("frp")
        if not isinstance(frp, dict):
            frp = {}
            try:
                host["frp"] = frp
            except Exception:
                pass
        return frp

    def _post_ui(self, fn):
        """把回调调度回 Qt 主线程（C17：隧道启停不得在主线程内同步阻塞）。

        走 `QTimer.singleShot(0, receiver, fn)`：给了 receiver 才会投递到该对象
        所属线程的事件循环，否则单 shot 会在**调用线程**执行——那正是跨线程碰
        控件崩溃的来源。
        """
        QTimer.singleShot(0, self.console, fn)

    def _monitor_label(self, idx):
        for s in self.monitors:
            if s.startswith("%d:" % idx):
                return s
        if len(self.monitors) > 1:
            return self.monitors[1]
        return self.monitors[0] if self.monitors else "1: 主显示器"

    @staticmethod
    def _region_text(region):
        # 第 100 条：缺键/非数字的 region（手改 config.json）不得抛 KeyError——
        # 那会让整个图形控制台构造失败、静默回落到命令行模式（"双击没反应"）。
        if not isinstance(region, dict):
            return ""
        try:
            return "%d,%d,%d,%d" % (region["left"], region["top"],
                                    region["width"], region["height"])
        except (KeyError, TypeError, ValueError):
            log.warning("采集区域配置非法（%r），输入框按空（全屏）显示", region)
            return ""

    def _region_out_of_bounds(self, region):
        """区域是否明显越界；越界返回 (可用宽, 可用高)，否则 None。

        第 100 条：mss 对越界区域**不报错**，只是返回全黑帧（实测 left/top=99999
        时 mean=0），于是观看端全黑、GUI 却显示"采集源已更新"、帧率正常。这里用
        所有显示器矩形的**并集边界**做保守校验。
        capture-008：旧实现只比 `max(宽,高)`、隐含原点为 0——副屏摆在主屏左侧/上方
        （坐标为负）时把合法区域判成越界。改为按并集四至比较，枚举失败时不做校验。
        """
        rects = [m for m in self.monitor_rects
                 if isinstance(m, dict) and all(k in m for k in ("left", "top", "width", "height"))]
        if not rects:
            return None
        left = min(int(m["left"]) for m in rects)
        top = min(int(m["top"]) for m in rects)
        right = max(int(m["left"]) + int(m["width"]) for m in rects)
        bottom = max(int(m["top"]) + int(m["height"]) for m in rects)
        if (region["left"] < left or region["top"] < top
                or region["left"] + region["width"] > right
                or region["top"] + region["height"] > bottom):
            return right - left, bottom - top
        return None

    # ---------- 主循环 ----------

    def run(self):
        """显示控制台并进入 Qt 主循环（`host.py` 在 `start_server()` 之后调用）。"""
        self.console.show()
        self.console.raise_()
        self.console.activateWindow()
        self._qapp.exec()

    # ---------- 事件 ----------

    def _copy_addr(self):
        addr = self._addr_var.get().strip()
        if not addr:
            self._set_status("暂无公网地址，请先在 frpc 区填写", error=True)
            return
        # 顶部地址编辑后也同步到配置与 frpc 区，避免只复制不保存
        frp = self._frp_cfg()
        frp["public_addr"] = addr
        self._save_cfg("host")
        self._frp_addr_var.set(addr)
        self._clip().set_text(addr)
        self._set_status("公网地址已复制到剪贴板并保存")

    def _copy_invite_code(self):
        """v2.0 · P0（一键接入）：生成邀请码并复制到剪贴板。

        队友在观看端粘贴它即建好频道（地址已带在里面），不用手抄 "IP:端口"——
        手抄是"连不上"这类故障的高发环节（错一位字符的症状是"连接提前关闭"，
        而两端日志都正常）。

        **地址来源**：优先用顶部「公网地址」框里的值（那是队友真正要连的地址）；
        没有就退回 frp 区的值。两者都没有则如实提示——**不猜、不用 127.0.0.1**
        （把回环地址做成邀请码，队友粘贴后必然连不上，而用户看不出原因）。
        """
        addr = (self._addr_var.get() or "").strip() or \
            (self._frp_addr_var.get() or "").strip()
        if not addr:
            self._set_status("还没有公网地址——请先在 frpc 区填写（隧道未配好时队友连不上）",
                             error=True)
            return
        # 房间名随邀请码一起走：队友粘贴后建好的频道**就叫这个名字**，
        # 而不是"频道1"——省掉"这个频道到底是哪支队"的一次确认。
        room_name = ""
        # getattr：测试替身可能没有这个输入框（只实现被断言到的那部分接口）。
        # 没有房间名不是错误——邀请码照样生成，只是队友那边看不到名字。
        room_var = getattr(self, "_room_name_var", None)
        if room_var is not None:
            try:
                room_name = (room_var.get() or "").strip()[:64]
            except Exception:
                room_name = ""
        try:
            code = invite.make_invite(addr, room_name)
        except invite.InviteError as e:
            self._set_status("生成邀请码失败：%s" % e, error=True)
            return
        try:
            self._clip().set_text(code)
        except Exception as e:
            messagebox.showerror("复制邀请码", "写入剪贴板失败：%s\n\n邀请码：%s" % (e, code),
                                 parent=self._win())
            return
        self._set_status("邀请码已复制：%s（发给队友，观看端粘贴即可）" % code)
        log.info("已生成并复制邀请码（地址 %s）", addr)

    def _save_cfg(self, section=None):
        """保存配置；失败时把原因明示到状态栏（cfg-013）。

        cfg-004 让 save_config 改为 fail-closed 并返回 False（另一实例持有跨进程锁
        时放弃写盘），而 11 个调用点无一跟进：状态栏照报"已应用/已保存"，实际设置
        只在本次运行内生效、重启即丢，唯一线索是 windowed 打包下看不见的 WARNING。
        """
        ok = save_config(self.runtime.cfg, section)
        if not ok:
            self._set_status("保存失败：另一实例正占用配置，改动仅本次运行有效", error=True)
        return ok

    def _save_room_name(self):
        """保存小队房间名（v2.0 · P1）。

        房间名**只影响显示**——不参与寻址、不参与鉴权，所以这里不做任何校验，
        连"重名""超长"都不拦（超长截断到 64 字符，与 common 的字段上限一致）。

        存的是 `host.room_name`；**立即生效**（下一拍房间广播就会带上新名字），
        不需要重启服务。
        """
        name = (self._room_name_var.get() or "").strip()[:64]
        host_cfg = self.runtime.cfg.get("host")
        if not isinstance(host_cfg, dict):
            self._set_status("配置结构异常，房间名未保存", error=True)
            return
        host_cfg["room_name"] = name
        self._room_name_var.set(name)
        if self._save_cfg("host"):
            self._set_status("房间名已保存：%s" % (name or "（未命名）"))
            # 立即广播一次：房间名变了，队友那边该看到新名字。
            try:
                self.runtime.broadcast_roster()
            except Exception:
                pass
        else:
            self._set_status("房间名保存失败（另一实例正占用配置）", error=True)

    def _frp_paste_config(self):
        """v2.0 · P0（一键接入）：粘贴 frpc 配置原文 → 自动填 token / 隧道 ID / 公网地址。

        用户最常卡住的就是这三个字段：填错一个字符的症状是"连接提前关闭"，
        而**两端日志都正常**——这类故障最难排查。粘贴一次配置把它们全填对，
        比让用户对着控制台文档逐字段抄要可靠得多。

        解析在 `invite.py`（纯函数，无副作用），这里只做 UI 接线：
        读剪贴板 → 解析 → 回填字段 → 如实报告**哪些字段没找到**。

        **不自动保存**：只回填输入框，由用户点「启动隧道」时统一保存——
        自动保存会覆盖用户已填的其它字段，而这三项的改动应当可见、可撤销。
        """
        try:
            text = self._clip().get_text()
        except Exception as e:
            messagebox.showerror(
                "粘贴配置", "读取剪贴板失败：%s\n\n"
                "请改用「Ctrl+V」把配置粘贴到下面的输入框里。" % e,
                parent=self._win())
            return
        if not (text or "").strip():
            messagebox.showinfo("粘贴配置", "剪贴板是空的。", parent=self._win())
            return
        try:
            out = invite.parse_frpc_config(text)
        except invite.InviteError as e:
            messagebox.showerror(
                "粘贴配置",
                "没能从这段文本里读出隧道信息：\n\n%s\n\n"
                "支持的格式示例：\n"
                "  [common]\n"
                "  server_addr = frps.example.com\n"
                "  token = 你的访问密钥\n"
                "  remote_port = 20001" % e,
                parent=self._win())
            return
        filled = []
        if out["token"]:
            self._frp_token_var.set(out["token"])
            filled.append("访问密钥")
        if out["tunnel_ids"]:
            self._frp_tunnel_var.set(out["tunnel_ids"])
            filled.append("隧道 ID")
        if out["public_addr"]:
            self._frp_addr_var.set(out["public_addr"])
            filled.append("公网地址")
        missing = []
        if not out["token"]:
            missing.append("访问密钥 token")
        if not out["public_addr"]:
            missing.append("公网地址（需要 server_addr 与 remote_port 都在配置里）")
        if missing:
            # **如实报告缺哪几项**，不静默留空——静默留空的症状是"启动隧道
            # 后连不上"，而用户完全不知道自己漏了什么。
            messagebox.showwarning(
                "粘贴配置",
                "已填好：%s\n\n没能从配置里读出：%s\n\n"
                "请手动补上后再启动隧道。" % ("、".join(filled) or "（无）",
                                              "、".join(missing)),
                parent=self._win())
        else:
            self._set_status("已从粘贴的配置填好：%s" % "、".join(filled))
        log.info("粘贴 frpc 配置：填好 %s%s",
                 "、".join(filled) or "（无）",
                 ("；缺 %s" % "、".join(missing)) if missing else "")

    def _frp_start(self):
        """保存隧道配置并启动 frpc。

        C17：`FrpManager.start()` 会阻塞到"轮询 1 秒确认 frpc 没有秒退"，在 UI
        回调里同步执行会让控制台冻结约 1 秒（日志区/客户端列表/性能区全部停更）。
        这里放进工作线程，结果经 `_post_ui` 回主线程更新状态栏。
        """
        frp = self._frp_cfg()
        frp["auto_start"] = bool(self._frp_auto_var.get())
        frp["token"] = self._frp_token_var.get().strip()
        frp["tunnel_ids"] = self._frp_tunnel_var.get().strip()
        frp["public_addr"] = self._frp_addr_var.get().strip()
        self._save_cfg("host")
        self._set_status("正在启动隧道…")
        frp_mgr = self.runtime.frp

        def _work():
            try:
                ok, msg = frp_mgr.start()
            except Exception as e:          # 兜底：工作线程异常也不得静默丢失原因
                ok, msg = False, "启动 frpc 失败: %s" % e
            if ok:
                # G11/net-039：自检线程原本只在 run_server 创建一次，而 frp.auto_start
                # 默认 False——绝大多数用户走 GUI 启动，那一刻 frpc 还没跑就根本不建
                # 线程，整条自检链（第 134 条/B2）永不可达、面板网络状态恒为"未跑"。
                # 启动成功后补建（内部幂等，不建第二条）。
                self.runtime.ensure_tunnel_selfcheck()
            self._post_ui(lambda: self._set_status(msg, error=not ok))

        threading.Thread(target=_work, name="frp-start", daemon=True).start()

    def _frp_stop(self):
        """停止 frpc（C17：`stop()` 最长阻塞 5 秒，同样移出主线程）。"""
        self._set_status("正在停止隧道…")
        frp_mgr = self.runtime.frp

        def _work():
            try:
                msg = frp_mgr.stop()
            except Exception as e:
                msg = "停止 frpc 失败: %s" % e
            self._post_ui(lambda: self._set_status(msg or "frpc 已停止"))

        threading.Thread(target=_work, name="frp-stop", daemon=True).start()

    def _capture_save(self):
        monitor = 1
        try:
            monitor = int(self._monitor_var.get().split(":")[0].strip())
        except Exception:
            pass
        region = None
        txt = self._region_var.get().strip()
        if txt:
            try:
                parts = [int(x.strip()) for x in txt.replace("，", ",").split(",")]
                # 第 33 条：宽/高必须为正，否则 0,0,0,0 之类会让 mss 每帧抛错、画面冻结
                if (len(parts) == 4 and parts[0] >= 0 and parts[1] >= 0
                        and parts[2] > 0 and parts[3] > 0):
                    region = {"left": parts[0], "top": parts[1],
                              "width": parts[2], "height": parts[3]}
                else:
                    self._set_status(
                        "区域格式错误：应为 左,上,宽,高（左/上≥0，宽/高须为正整数）", error=True)
                    return
            except Exception:
                self._set_status(
                    "区域格式错误：应为 左,上,宽,高（左/上≥0，宽/高须为正整数）", error=True)
                return
            # 第 100 条：越界区域 mss 不报错、只给全黑帧 → 观看端全黑而状态栏仍说
            # "已更新"。这里提前拦下并说明原因。
            bounds = self._region_out_of_bounds(region)
            if bounds is not None:
                self._set_status(
                    "区域超出显示器范围：%d,%d,%d,%d（最大可用 %dx%d）" % (
                        region["left"], region["top"], region["width"],
                        region["height"], bounds[0], bounds[1]), error=True)
                return
        backend = self._backend_var.get().strip().lower() or "mss"
        self.runtime.update_capture(monitor=monitor, region=region, backend=backend)
        self._set_status("采集源已更新（显示器 %d / 后端 %s）" % (monitor, backend))

    def _reset_fullscreen(self):
        """一键恢复全屏采集：清空区域配置并立即应用。"""
        self._region_var.set("")
        self._capture_save()
        self._set_status("已恢复全屏采集")

    def _update_check_toggle(self):
        """dist-009：勾选/取消「检查更新」即刻落盘并生效。

        开启才允许向 api.github.com 外连（默认关闭 = 不外连）；取消后
        `update_check.enabled()` 立即为 False，后台检查与启动检查都随之停住。
        """
        on = bool(self._update_check_var.get())
        cfg = self.runtime.cfg
        sec = cfg.get("update_check")
        if not isinstance(sec, dict):
            sec = {}
            cfg["update_check"] = sec
        sec["enabled"] = on
        self._save_cfg("update_check")
        if on:
            # G28/ui-040：勾选后本会话原先不触发任何检查——update_check 是一次性检查
            # 且只有启动期调用，opt-in 要等下次启动才生效，而状态栏却写"每 24 小时
            # 向 GitHub 查询一次"（双重谎报）。勾选即补一次后台检查。
            update_check.start_background_check(cfg, self._show_update_hint, role="host")
        else:
            # 第 9 轮：取消勾选 = 不再提示，入口也要收起，否则按钮留在界面上
            # 点开还是不连网的旧版本页
            self._apply_update_hint(None)
        self._set_status("更新检查已%s%s" % (
            "开启（每 24 小时向 GitHub 查询一次）" if on else "关闭（不再外连）", ""))

    def _trans_save(self):
        """保存并即时应用传输参数：监听地址 / 注册策略 / fps / JPEG 质量 / 缩放 / 自适应 / 准入。

        监听地址只落盘，需重启共享端才生效（监听 socket 在启动时绑定一次）；重启前
        在状态栏明确说明，避免用户以为「改了没用」。
        """
        host = self._host_cfg()
        try:
            fps = int(self._fps_var.get().strip())
            quality = int(self._quality_var.get().strip())
            scale = float(self._scale_var.get().strip())
            if not (1 <= fps <= 240):
                raise ValueError("fps 应在 1~240")
            if not (1 <= quality <= 100):
                raise ValueError("JPEG 质量应在 1~100")
            if not (0.1 <= scale <= 2.0):
                raise ValueError("缩放系数应在 0.1~2.0")
        except ValueError as exc:
            self._set_status("传输参数格式错误（%s）" % exc, error=True)
            return
        listen = self._listen_var.get().strip()
        if not listen or any(ch.isspace() for ch in listen):
            self._set_status(
                "监听地址格式错误：仅本机填 127.0.0.1，允许局域网直连填 0.0.0.0", error=True)
            return
        policy = REGISTER_LABEL_TO_KEY.get(self._reg_var.get(), "open")
        host["fps"] = fps
        host["jpeg_quality"] = quality
        host["scale"] = scale
        host["listen_host"] = listen
        # ui-006：setdefault 在键存在但为标量时会把标量原样返回（赋值即 TypeError），
        # 这里显式判型重建
        perf = host.get("perf")
        if not isinstance(perf, dict):
            perf = {}
            host["perf"] = perf
        perf["adaptive"] = bool(self._adaptive_var.get())
        auth = host.get("auth")
        if not isinstance(auth, dict):
            auth = {}
            host["auth"] = auth
        auth["enabled"] = bool(self._auth_var.get())
        auth["allow_register"] = policy
        self._save_cfg("host")
        with self.runtime.slot_lock:
            self.runtime.slot["fps"] = fps
            self.runtime.slot["quality"] = quality
            self.runtime.slot["scale"] = scale
        bound = getattr(self.runtime, "bound_addr", None) or "0.0.0.0"
        # A0：回环双栈时 bound_addr 会带 "（+[::1]）" 后缀（如实反映两个监听地址），
        # 比较监听地址是否变化时必须取基础地址，否则每次保存都会误报"需重启生效"。
        bound_base = str(bound).split("（")[0].strip()
        restart_hint = ""
        if listen != bound_base:
            restart_hint = "；监听地址改动需重启共享端生效"
        self._set_status(
            "传输设置已应用：监听=%s，注册=%s，fps=%d，质量=%d，缩放=%.2f，自适应=%s，准入=%s%s" % (
                listen, policy, fps, quality, scale,
                "开" if self._adaptive_var.get() else "关",
                "开" if self._auth_var.get() else "关", restart_hint))

    def _open_accounts(self):
        """B3（实现方案 §5）：账户管理窗——本地列表/添加/删除/改密，不动协议与注册策略。

        ui-005：单例守卫——连点会叠多个窗口，旧窗列表陈旧、两边操作互相覆盖；
        已开着则前置聚焦并直接返回。
        """
        win = getattr(self, "_accounts_win", None)
        if win is not None:
            try:
                if win.isVisible():
                    win.raise_()
                    win.activateWindow()
                    return
            except Exception:
                pass
            self._accounts_win = None
        accounts = getattr(self.runtime, "accounts", None)
        if accounts is None:
            messagebox.showwarning(APP_NAME, "共享端尚未初始化账户表，稍后再试",
                                   parent=self._win())
            return
        try:
            is_bootstrap = register_policy(self._section(self._host_cfg(), "auth")) == "bootstrap"
        except Exception:
            is_bootstrap = False
        self._accounts_win = _AccountsDialog(accounts, is_bootstrap, parent=self._win())
        self._accounts_win.show()
        self._accounts_win.raise_()

    def _on_export_diag(self):
        """B2（第 134 条）：一键导出诊断包（脱敏 config + 近两日日志 + 运行时概况）。

        ui-008：压缩（最多 ~60MB 日志）改到工作线程——旧实现在 UI 主线程同步压缩，
        界面冻结数秒；`data_dir()` 为 None（无可写数据目录）时旧实现拼接路径抛
        TypeError，这里给明确提示；加可重入守卫防连点叠导出。
        """
        if getattr(self, "_diag_exporting", False):
            messagebox.showinfo(APP_NAME, "上一次诊断包仍在导出中，请稍候", parent=self._win())
            return
        extra = []
        try:
            snap = self.runtime.get_snapshot()
        except Exception:
            snap = {}
        clients = snap.get("clients")
        if clients is not None:
            extra.append("在线观众数: %d" % len(clients))
        ns = snap.get("net_status") or {}
        state = ns.get("state", "unknown")
        if state == "ok":
            extra.append("最近公网自检: 通过（%s）" % ns.get("detail", ""))
        elif state == "fail":
            extra.append("最近公网自检: 失败（%s）" % ns.get("detail", ""))
        else:
            extra.append("最近公网自检: 未运行")
        # net-051：把**各观看端报上来的实测体验**落进诊断包。"共享端这边一切正常，
        # 观众说卡"是这个项目最难查的一类问题，而报告里原本只有本端的发送速率，
        # 看不到任何一端"到底卡在哪"——现在每个在线观众一行。
        for c in (clients or []):
            fb = c.get("fb")
            age = c.get("fb_age_s")
            who = c.get("username") or c.get("addr") or "?"
            if not fb:
                extra.append("观看体验[%s]: 未上报" % who)
            elif age is not None and age > FB_MAX_AGE_S:
                extra.append("观看体验[%s]: 已过期（%.0f 秒前上报）" % (who, age))
            else:
                extra.append("观看体验[%s]: RTT %.0f ms · 积压 %.0f ms · 丢帧 %.2f%%"
                             " · 单帧解码 %.2f ms" % (
                                 who, fb.get("rtt_ms", 0.0), fb.get("backlog_ms", 0.0),
                                 fb.get("drop_pct", 0.0), fb.get("decode_ms", 0.0)))
        base_dir = data_dir()
        if not base_dir:
            messagebox.showwarning(APP_NAME, "找不到可写的数据目录，无法导出诊断包",
                                   parent=self._win())
            return
        logs_dir = os.path.join(base_dir, "logs")
        # dist-017：必须给工作线程一份**快照**——旧实现把活动中的 config 字典直接交给
        # 压缩线程，而主线程随时可能改它（勾选"检查更新"会新增顶层键、改采集区域会写
        # capture 节），diag.redact 递归 `.items()` 遍历时抛
        # `RuntimeError: dictionary changed size during iteration` → 用户看到"导出失败"；
        # 即使不抛也可能打出半新半旧的 config.json。
        cfg = copy.deepcopy(self.runtime.cfg)
        extra_text = "\n".join(extra)
        self._diag_exporting = True
        try:
            self._set_status("正在导出诊断包…")
        except Exception:
            pass

        def _fail(err):
            # ui-022：旧写法 `except Exception as e: self._post_ui(lambda: ...(e))`，
            # `except ... as e` 会在块尾隐式解绑 `e`，而回调是延迟执行的——真正跑到时
            # `e` 早已被解绑，抛 NameError。结果是双重的：失败弹框永不出现，且
            # `_finish_export` 是 `_diag_exporting = False` 的唯一复位点，回调一崩
            # 守卫就永久停在 True，此后每次点击只得到"上一次诊断包仍在导出中"。
            # 改为把 err 作为**参数**同步传进来（形参不会被解绑）。
            self._post_ui(lambda: self._finish_export(None, "", err))

        def _work():
            try:
                report = diag.build_report_text(cfg, extra_text=extra_text)
                # 计划 §4.2.2：zip 落到 %LOCALAPPDATA%\CoopPeek\logs\
                path = diag.build_report_zip(logs_dir, config=cfg,
                                             logs_dir=logs_dir,
                                             extra_text=extra_text,
                                             pid=os.getpid())
            except Exception as e:      # 工作线程异常也必须回到主线程反馈
                _fail(e)
                return
            self._post_ui(lambda: self._finish_export(path, report, None))

        threading.Thread(target=_work, name="diag-export", daemon=True).start()

    def _finish_export(self, path, report, error):
        """diag 导出完成（主线程）：弹结果并把报告文本复制到剪贴板。"""
        self._diag_exporting = False
        if error is not None:
            log.warning("诊断包导出失败: %s", error)
            messagebox.showerror("导出失败", "诊断包导出失败：%s" % error,
                                 parent=self._win())
            return
        copied = ""
        try:
            self._clip().set_text(report)
            copied = "\n\n报告文本已同时复制到剪贴板。"
        except Exception:
            pass
        messagebox.showinfo(
            "导出成功",
            "诊断包已保存到：\n%s%s\n\n配置中的凭据/用户名已自动脱敏；"
            "日志仍可能包含 IP、地址等信息，请只发给信任的支持者。"
            % (path, copied), parent=self._win())

    def _on_quit(self):
        # ui-017：退出时摘除日志 handler（并关闭队列），避免全局 logger 长期持有
        try:
            logging.getLogger(logger_mod.LOGGER_NAME).removeHandler(self._log_handler)
            self._log_handler.close()
        except Exception:
            pass
        for timer in (getattr(self, "_log_timer", None), getattr(self, "_poll_timer", None)):
            try:
                timer.stop()
            except Exception:
                pass
        self._set_status("正在退出…")
        try:
            self._win().close()
        except Exception:
            pass
        try:
            self._qapp.quit()
        except Exception:
            pass

    def _win(self):
        """取"当前窗口"作为弹窗父窗（测试替身环境下回退到 `root`）。

        为什么要这个访问器：多份测试用 `HostConsole.__new__` 构造替身，只注入
        `root`（Tk 时代的窗口句柄）与几个 `*_var`，不注 `console`。业务方法里直接
        写 `self.console` 时，这些替身会抛 AttributeError——而它们测的是业务逻辑
        （邀请码内容、缺字段提示），不是窗口类型。给一个回退口，两边都成立。
        """
        win = getattr(self, "console", None)
        if win is not None:
            return win
        return getattr(self, "root", None)

    def _clip(self):
        """剪贴板访问器（Qt 优先、回退到替身 `root` 的 Tk 形态）。"""
        return _Clipboard(self._win())

    def _set_status(self, text, error=False):
        """状态栏一句话（error=True 时标红，让校验失败与成功提示在外观上可区分）。"""
        try:
            self._win().set_status(text, error=bool(error))
        except Exception:
            pass

    # ---------- 轮询刷新 ----------

    def _drain_log(self):
        """把日志队列排空到日志区。

        第 38 条：一次刷新异常不得中断日志链；第 58 条：超过上限从顶部删除
        （由 `ui.host.console.append_log` 内部维护）。
        """
        try:
            while True:
                try:
                    line = self._log_handler.queue.get_nowait()
                except queue.Empty:
                    break
                self._win().append_log(line)
        except Exception as e:
            log.debug("日志区刷新忽略: %s", e)

    def _poll(self):
        """每 500ms 取一次运行时快照并刷新界面。

        第 38 条：`_refresh` 移入 try——一次刷新异常不再让轮询链永久停摆
        （旧实现 `_refresh` 在 try 外抛错后 after 不执行，控制台从此停在旧值，
        看似卡死）。定时器本身由 Qt 维护，不需要在 finally 里重排。
        """
        try:
            snap = self.runtime.get_snapshot()
            if snap is not None:
                self._refresh(snap)
        except Exception as e:
            # 必须带 traceback：只打 str(e) 时，PySide6 的参数类型错误只有一行
            # "called with wrong argument types: setText(str, int)"，既没有调用点
            # 也没有是哪个控件——实测排查时只能靠猜（2026-11-13）。
            log.warning("状态刷新失败: %s", e, exc_info=True)

    def _refresh(self, snap):
        # 服务状态（第 18 条：绑定失败时显示真实错误，不再无条件报“已启动”）
        if snap.get("startup_error"):
            self._win().set_server_status(
                "服务启动失败：%s" % snap["startup_error"], "error")
        elif snap.get("server_up"):
            self._win().set_server_status(
                "监听 %s:%d · 已启动 · 准入%s" % (
                    snap.get("bound_addr", "0.0.0.0"),
                    snap["port"], "开启" if snap["auth_enabled"] else "关闭"),
                "ok")
        else:
            self._win().set_server_status("服务未启动", "idle")
        # frpc 状态
        self._win().set_frp_status("运行中" if snap["frp_running"] else "已停止",
                                    running=bool(snap["frp_running"]))
        # B2（第 134 条）：公网自检结论行。ts==0 表示尚未跑过
        # （未配置 public_addr 或 frpc 未启动时 _start_tunnel_selfcheck 直接跳过）。
        ns = snap.get("net_status") or {}
        ts = ns.get("ts") or 0.0
        # net-023：结论带时效——隧道重启/掉线后旧结论不可信；
        # 自检每 10 分钟自动复检，超过 15 分钟的结论额外标注
        _stale = bool(ts) and (time.time() - float(ts)) > 900
        if ts and ns.get("state") == "ok":
            self._win().set_net_status(
                "公网自检：通过 ✅ %s%s" % (
                    time.strftime("%H:%M", time.localtime(ts)),
                    "（结论已超 15 分钟，隧道可能已变化）" if _stale else ""),
                "ok")
        elif ts:
            self._win().set_net_status(
                "公网自检：失败 — %s（详见运行日志）" % ns.get("detail", ""), "error")
        else:
            self._win().set_net_status(
                "公网自检：未运行（配置 public_addr 并启动 frpc 后自动执行）", "idle")
        # 客户端列表（C18：增量刷新在 `ui.host.console.set_clients` 内实现——
        # 行数与各行值都没变时完全不动，只有值变化的行走 update_data）
        rows = []
        for c in snap["clients"]:
            quality = self._fmt_quality(c.get("fb"), c.get("fb_age_s"))
            rows.append((
                c.get("username") or "—",
                self._fmt_addr(c.get("addr")),
                self._fmt_uptime(c["uptime_s"]),
                "%.0f KB/s" % c["rate_kbps"],
                "%.1f MB" % c["total_mb"],
                quality,
                # net-051：三态要在色上分得开——"未上报/已过期"是异常态，
                # 只有真的有数据才亮成正常色。全亮会让"队友掉线了"看着像正常。
                quality not in ("未上报", "已过期"),
            ))
        self._win().set_clients(rows)
        # 性能
        p = snap["perf"]
        codec_txt = ""
        if p.get("codec_name"):
            codec_txt = " · 编码器 %s · 码率 %d Kbps" % (
                p["codec_name"], p.get("bitrate_kbps", 0))
        elif p.get("bitrate_kbps", 0) <= 0:
            codec_txt = " · JPEG"
        self._win().set_perf_text(
            "采集 %d fps · 编码 %d fps · 发送 %d fps · 帧率档 %d · 质量 %d · 缩放 %.2f · 编码 %.1f ms · 发送 %.1f ms%s"
            % (p["capture_fps"], p.get("encode_fps", 0), p["send_fps"], p["fps_now"],
               p["quality"], p["scale"], p["encode_ms"], p["avg_send_ms"], codec_txt))
        # 公网地址同步（frpc 区可能修改过）；正在编辑顶部地址时不覆盖用户输入
        # ——该判断在 `ui.host.console.set_public_addr` 里（按焦点判断）。
        self._win().set_public_addr(snap["public_addr"])

    @staticmethod
    def _fmt_addr(addr):
        """把客户端地址格式化成一行文字。

        为什么需要这一步（v2.1 真实窗口实测，2026-11-13）：`ClientInfo.addr` 是
        socket 的 `(ip, port)` **元组**，不是字符串。Tk 的 `Treeview` 插入时会
        自己 `str()` 化，所以旧版直接塞元组完全看不出问题；Qt 的
        `QLabel.setText` 严格只收 `str`，于是每次 500ms 轮询都抛
        `TypeError: QLabel.setText(str, int)`，被 `_poll` 的兜底吞成一行
        「状态刷新失败」——表现为**整个客户端列表不刷新**，而其余状态正常，
        极易误判成网络问题。

        保留 TCP/UDP 两种形态：TCP 是 `(ip, port)`，UDP 不收客户端地址，
        但单测替身可能给别的形状，兜底统一转字符串而不是崩。
        """
        if isinstance(addr, (tuple, list)) and len(addr) == 2:
            return "%s:%s" % (addr[0], addr[1])
        return str(addr) if addr is not None else "—"

    @staticmethod
    def _fmt_uptime(seconds):
        seconds = int(seconds)
        if seconds < 60:
            return "%ds" % seconds
        if seconds < 3600:
            return "%dm%02ds" % (seconds // 60, seconds % 60)
        return "%dh%02dm" % (seconds // 3600, (seconds % 3600) // 60)

    @staticmethod
    def _fmt_quality(fb, age_s):
        """把一条质量反馈（common.parse_feedback 的结果）格式化成表格里的一格。

        net-051：三种状态要分得开，否则用户读不出含义——
          未上报：这一端还没发过反馈（旧版观看端，或反馈开关关了）；
          已过期：曾经发过，但最近 10 秒没发（该端掉线了，或它自己卡到发不出）；
          有数据：正常显示（延迟 / 积压 / 丢帧）。
        """
        if not fb:
            return "未上报"
        if age_s is not None and age_s > FB_MAX_AGE_S:
            return "已过期"
        parts = []
        rtt = fb.get("rtt_ms", 0.0)
        if rtt > 0:
            parts.append("RTT %dms" % round(rtt))
        backlog = fb.get("backlog_ms", 0.0)
        if backlog >= 200:
            parts.append("积压 %dms" % round(backlog))
        drop = fb.get("drop_pct", 0.0)
        if drop >= 1.0:
            parts.append("丢帧 %.1f%%" % drop)
        return " · ".join(parts) if parts else "正常"
