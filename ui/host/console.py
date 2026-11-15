# -*- coding: utf-8 -*-
"""共享端控制台（Qt）：左侧导航 + 右侧主区，日志固定 8 行（用户选定）。

为什么从「纵向堆卡片」改成「侧栏 + 主区」
--------------------------------------------
Tk 版是 5 张卡片 + 日志区 + footer 全部 `pack` 在一个无尺寸约束的窗口里，后果：
小屏时前面几张卡片把日志区压成 0 高——而共享端排障几乎全靠日志。同时三张
结构相似的卡片（frpc / 传输 / 采集）视觉权重相同，看不出主次。

现在：侧栏切换分组（概览 / 隧道 / 传输 / 采集 / 观看端），主区只显示当前组；
日志固定 8 行**不参与伸缩**，因此窗口布局在会话中绝对稳定。

布局与数据的接缝
------------------
本模块不持有业务状态：`set_*` 接收 `host.py` 的快照字段并呈现。
`HostConsole` 类名保留（host.py 与多份测试按此名引用）。
"""
import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import ui.tokens as T
import ui.widgets as W

log = logging.getLogger(__name__)

#: 导航条目：(内部键, 显示名)
NAV_ITEMS = (
    ("overview", "概览"),
    ("tunnel", "隧道"),
    ("transport", "传输"),
    ("capture", "采集"),
    ("clients", "观看端"),
)

#: 日志保留行数上限（对齐旧版第 58 条：只 insert 不删会让 Tcl/Qt 文本区无上限增长）
MAX_LOG_LINES = 2000


class NavButton(QPushButton):
    """侧栏导航项：选中时柔和底 + 左侧 3px 紫条。

    用自绘紫条而非整行紫底：旧版整行高亮把强调色用成了"大面积色块"，
    是"紫色用太满"的直接来源之一。
    """

    def __init__(self, key, label, parent=None):
        super().__init__(label, parent)
        self.key = key
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("NavItem")
        self._refresh_style()

    def _refresh_style(self):
        checked = self.isChecked()
        bar = T.ACCENT if checked else "transparent"
        bg = T.BG_HOVER if checked else "transparent"
        color = T.FG_PRIMARY if checked else T.FG_SECONDARY
        self.setStyleSheet(
            "QPushButton#NavItem {"
            "  text-align: left;"
            "  padding: 8px 12px 8px 14px;"
            "  border: none;"
            "  border-left: 3px solid %(bar)s;"
            "  background: %(bg)s;"
            "  color: %(color)s;"
            "  border-radius: 0px;"
            "  font-size: %(fs)dpx;"
            "}"
            "QPushButton#NavItem:hover { background: %(hover)s; color: %(fg)s; }"
            % {"bar": bar, "bg": bg, "color": color, "fs": T.FS_BODY,
               "hover": T.BG_HOVER, "fg": T.FG_PRIMARY}
        )

    def setChecked(self, value):  # noqa: N802 - Qt 命名
        super().setChecked(value)
        self._refresh_style()


class ClientRow(W.ListRow):
    """已连接观看端的一行（自绘，无表头无网格线）。"""

    def __init__(self, parent=None):
        super().__init__(height=T.ROW_H, parent=parent)
        self.avatar = W.InitialAvatar("?", size=26)
        self.name_label = W.make_label("", "Body")
        self.addr_label = W.make_label("", "Mono")
        self.uptime_label = W.make_label("", "Tiny")
        self.rate_label = W.make_label("", "Mono")
        self.quality_pill = W.Pill("", active=False)

        self.add(self.avatar)
        self.add(self.name_label, stretch=1)
        self.add(self.addr_label, stretch=1)
        self.add(self.uptime_label)
        self.add(self.rate_label)
        self.add(self.quality_pill)

    def update_data(self, name, addr, uptime, rate, total, quality, quality_ok=True):
        """一行观看端的全部信息位。

        `total`（累计流量）在窄窗口下会被主区的拉伸吞掉，但仍保留：旧版表格里有
        这一列，且排障时"这个客户端到底收了多少"是有意义的量。
        """
        self.avatar.set_name(name)
        if self.name_label.text() != name:
            self.name_label.setText(name)
        if self.addr_label.text() != addr:
            self.addr_label.setText(addr)
        if self.uptime_label.text() != uptime:
            self.uptime_label.setText(uptime)
        rate_txt = "%s · %s" % (rate, total)
        if self.rate_label.text() != rate_txt:
            self.rate_label.setText(rate_txt)
        if self.quality_pill.text() != quality:
            self.quality_pill.set_active(quality_ok, quality)


class HostConsole(QWidget):
    """共享端控制台窗口。

    对外信号（由 host.py 的启动代码连接，本模块不直接调业务方法）：
    - `quit_requested()` / `export_diag_requested()` / `accounts_requested()`
    - `tunnel_start_requested()` / `tunnel_stop_requested()` / `tunnel_paste_requested()`
    - `transport_apply_requested(dict)` / `capture_apply_requested(dict)`
    - `room_name_saved(str)` / `invite_copy_requested()` / `update_check_toggled(bool)`
    - `update_click_requested()` / `background_pick_requested()`（保留位，共享端暂不用）
    """

    quit_requested = Signal()
    export_diag_requested = Signal()
    accounts_requested = Signal()
    tunnel_start_requested = Signal()
    tunnel_stop_requested = Signal()
    tunnel_paste_requested = Signal()
    transport_apply_requested = Signal(dict)
    capture_apply_requested = Signal(dict)
    room_name_saved = Signal(str)
    invite_copy_requested = Signal()
    update_check_toggled = Signal(bool)
    update_click_requested = Signal()

    def __init__(self, monitors=None, parent=None):
        super().__init__(parent)
        self.setObjectName("RootSurface")
        self.setWindowTitle("联机一眼 CoopPeek · 共享端控制台")
        self.resize(920, 680)

        self._monitors = list(monitors or [])
        self._nav_buttons = {}
        self._client_rows = []
        self._client_rows_cache = []
        self._update_btn = None       # 测试绑定点（旧 host_ui 同名属性）
        self._update_url = None
        self._update_hint = ""

        self._build()
        self._set_page("overview")

    # ------------------------------- 构建 -------------------------------

    def _build(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        root.addWidget(self._build_main(), stretch=1)

    def _build_sidebar(self):
        side = QFrame(self)
        side.setObjectName("IconRail")
        side.setFixedWidth(T.HOST_SIDEBAR_W)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(0, T.SP_L, 0, T.SP_M)
        lay.setSpacing(0)

        title = W.make_label("联机一眼", "Title")
        title.setContentsMargins(T.SP_M, 0, T.SP_M, 0)
        lay.addWidget(title)
        subtitle = W.make_label("共享端控制台", "Secondary")
        subtitle.setContentsMargins(T.SP_M, 0, T.SP_M, 0)
        lay.addWidget(subtitle)
        lay.addSpacing(T.SP_M)

        for key, label in NAV_ITEMS:
            btn = NavButton(key, label)
            btn.clicked.connect(lambda _=False, k=key: self._set_page(k))
            lay.addWidget(btn)
            self._nav_buttons[key] = btn

        lay.addStretch(1)

        self._btn_accounts = QPushButton("账户管理")
        self._btn_accounts.setObjectName("Ghost")
        self._btn_accounts.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_accounts.clicked.connect(self.accounts_requested.emit)
        lay.addWidget(self._btn_accounts)

        self._btn_diag = QPushButton("导出诊断包")
        self._btn_diag.setObjectName("Ghost")
        self._btn_diag.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_diag.clicked.connect(self.export_diag_requested.emit)
        lay.addWidget(self._btn_diag)

        self._btn_quit = QPushButton("退出")
        self._btn_quit.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_quit.clicked.connect(self.quit_requested.emit)
        lay.addWidget(self._btn_quit)
        return side

    def _build_main(self):
        main = QWidget(self)
        main.setObjectName("RootSurface")
        lay = QVBoxLayout(main)
        lay.setContentsMargins(T.SP_L, T.SP_L, T.SP_L, T.SP_M)
        lay.setSpacing(T.SP_M)

        # 顶部状态行（服务状态 + 公网自检）
        self._srv_status = W.make_label("服务未启动", "Secondary")
        lay.addWidget(self._srv_status)
        self._net_status_label = W.make_label("", "Tiny")
        lay.addWidget(self._net_status_label)

        # 页面栈（滚动容器让「一屏塞不下」不再切断内容）
        self._stack = QStackedWidget(self)
        lay.addWidget(self._stack, stretch=1)
        self._pages = {}
        for key, _label in NAV_ITEMS:
            page = W.ScrollArea()
            # 内容列限宽 + 左对齐：窗口拉宽时右侧留白，而不是把标签与输入框
            # 越拉越开（截图验证过，铺满时读起来像"未完成的表单"）。
            page.set_max_content_width(T.MAX_CONTENT_W)
            self._stack.addWidget(page)
            self._pages[key] = page

        self._build_overview()
        self._build_tunnel()
        self._build_transport()
        self._build_capture()
        self._build_clients()

        # 日志区：固定 8 行、不参与伸缩（用户选定）
        lay.addWidget(W.make_divider())
        log_head = QHBoxLayout()
        log_head.setSpacing(T.SP_S)
        log_head.addWidget(W.make_label("运行日志", "Heading"))
        log_head.addStretch(1)
        self._log_count = W.make_label("", "Tiny")
        log_head.addWidget(self._log_count)
        lay.addLayout(log_head)

        self._log_text = QTextEdit(self)
        self._log_text.setReadOnly(True)
        self._log_text.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self._log_text.setFixedHeight(T.LOG_LINES * 16 + 16)
        self._log_text.setStyleSheet(
            "QTextEdit { background: %s; color: %s; border: none; border-radius: %dpx;"
            " padding: 8px; font-size: %dpx; }"
            % (T.BG_INPUT, T.FG_SECONDARY, T.RADIUS_SM, T.FS_TINY)
        )
        lay.addWidget(self._log_text)

        # footer
        footer = QHBoxLayout()
        footer.setSpacing(T.SP_S)
        self._status_var_label = W.make_label("就绪", "Secondary")
        footer.addWidget(self._status_var_label, stretch=1)
        lay.addLayout(footer)
        return main

    def _page(self, key):
        """取某页的滚动容器（内容列已限宽，见 `_build_main`）。"""
        return self._pages[key]

    def _build_overview(self):
        page = self._page("overview")

        card = W.Card("公网地址")
        self._addr_var_label = QLineEdit()
        self._addr_var_label.setPlaceholderText("frpc 隧道分配的 域名:端口")
        card.add(self._addr_var_label)

        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        link = W.LinkLabel("服务商控制台")
        row.addWidget(link)
        row.addStretch(1)
        self._btn_invite = QPushButton("复制邀请码")
        self._btn_invite.setObjectName("Primary")
        self._btn_invite.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_invite.clicked.connect(self.invite_copy_requested.emit)
        row.addWidget(self._btn_invite)
        card.body.addLayout(row)
        page.add(card)

        room = W.Card("小队房间名")
        rrow = QHBoxLayout()
        rrow.setSpacing(T.SP_S)
        self._room_name_edit = QLineEdit()
        self._room_name_edit.setPlaceholderText("队友在观看端看到的名字（只影响显示）")
        rrow.addWidget(self._room_name_edit, stretch=1)
        btn = QPushButton("保存")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(
            lambda: self.room_name_saved.emit(self._room_name_edit.text().strip()))
        rrow.addWidget(btn)
        room.body.addLayout(rrow)
        page.add(room)

        perf = W.Card("实时性能")
        self._perf_var = W.make_label("-", "Mono")
        self._perf_var.setWordWrap(True)
        perf.add(self._perf_var)
        page.add(perf)

    def _build_tunnel(self):
        page = self._page("tunnel")
        card = W.Card("frpc 隧道")

        self._frp_status = W.make_label("已停止", "Secondary")
        card.add(self._frp_status)

        self._frp_auto_var = QCheckBox("程序启动时自动开启隧道")
        card.add(self._frp_auto_var)

        self._frp_token_edit = QLineEdit()
        self._frp_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        card.add(self._form_row("访问密钥 token", self._frp_token_edit))
        self._frp_tunnel_edit = QLineEdit()
        card.add(self._form_row("隧道 ID", self._frp_tunnel_edit))
        self._frp_addr_edit = QLineEdit()
        card.add(self._form_row("公网地址", self._frp_addr_edit))

        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        start = QPushButton("启动隧道")
        start.setObjectName("Primary")
        start.setCursor(Qt.CursorShape.PointingHandCursor)
        start.clicked.connect(self.tunnel_start_requested.emit)
        row.addWidget(start)
        stop = QPushButton("停止隧道")
        stop.setCursor(Qt.CursorShape.PointingHandCursor)
        stop.clicked.connect(self.tunnel_stop_requested.emit)
        row.addWidget(stop)
        paste = QPushButton("粘贴配置")
        paste.setCursor(Qt.CursorShape.PointingHandCursor)
        paste.clicked.connect(self.tunnel_paste_requested.emit)
        row.addWidget(paste)
        row.addStretch(1)
        card.body.addLayout(row)
        page.add(card)

    def _build_transport(self):
        page = self._page("transport")
        card = W.Card("传输参数")

        self._listen_edit = QLineEdit()
        card.add(self._form_row("监听地址", self._listen_edit))
        card.add(W.make_label("127.0.0.1=仅本机与 frp 隧道可连（默认）；0.0.0.0=允许局域网直连",
                              "Tiny"))

        self._reg_combo = QComboBox()
        card.add(self._form_row("账户注册", self._reg_combo))

        self._fps_edit = QLineEdit()
        card.add(self._form_row("目标帧率 fps", self._fps_edit))
        self._quality_edit = QLineEdit()
        card.add(self._form_row("JPEG 质量", self._quality_edit))
        self._scale_edit = QLineEdit()
        card.add(self._form_row("缩放系数", self._scale_edit))

        switches = QHBoxLayout()
        switches.setSpacing(T.SP_L)
        self._adaptive_var = QCheckBox("自适应画质")
        switches.addWidget(self._adaptive_var)
        self._auth_var = QCheckBox("账户准入")
        switches.addWidget(self._auth_var)
        self._update_check_var = QCheckBox("检查更新")
        self._update_check_var.toggled.connect(self.update_check_toggled.emit)
        switches.addWidget(self._update_check_var)

        self._update_btn = QPushButton("有新版 · 前往下载")
        self._update_btn.setObjectName("Primary")
        self._update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_btn.clicked.connect(self.update_click_requested.emit)
        self._update_btn.setVisible(False)
        switches.addWidget(self._update_btn)
        switches.addStretch(1)
        card.body.addLayout(switches)

        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        apply_btn = QPushButton("应用传输设置")
        apply_btn.setObjectName("Primary")
        apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_btn.clicked.connect(lambda: self.transport_apply_requested.emit(self.transport_values()))
        row.addWidget(apply_btn)
        row.addStretch(1)
        card.body.addLayout(row)
        page.add(card)

    def _build_capture(self):
        page = self._page("capture")
        card = W.Card("采集源")

        self._monitor_combo = QComboBox()
        self._monitor_combo.addItems(self._monitors or ["显示器 1"])
        card.add(self._form_row("显示器", self._monitor_combo))

        self._region_edit = QLineEdit()
        self._region_edit.setPlaceholderText("左,上,宽,高（留空=全屏）")
        card.add(self._form_row("区域", self._region_edit))

        self._backend_combo = QComboBox()
        self._backend_combo.addItems(["mss", "dxgi"])
        card.add(self._form_row("采集后端", self._backend_combo))

        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        apply_btn = QPushButton("应用采集设置")
        apply_btn.setObjectName("Primary")
        apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_btn.clicked.connect(lambda: self.capture_apply_requested.emit(self.capture_values()))
        row.addWidget(apply_btn)
        reset = QPushButton("恢复全屏")
        reset.setCursor(Qt.CursorShape.PointingHandCursor)
        reset.clicked.connect(self._on_reset_fullscreen)
        row.addWidget(reset)
        row.addStretch(1)
        card.body.addLayout(row)
        page.add(card)

    def _build_clients(self):
        page = self._page("clients")
        card = W.Card("已连接观看端")
        self._clients_empty = W.EmptyState("还没有观看端连接")
        card.add(self._clients_empty)
        page.add(card)
        self._clients_card = card

    def _form_row(self, label, field):
        """表单行：固定宽度的暗色标签 + 可拉伸输入。

        标签用固定像素宽（不是字符宽）：中文标签宽度不受字符数控制，
        按字符对齐会让"监听地址"与"JPEG 质量"两列错开。
        """
        row = QHBoxLayout()
        row.setSpacing(T.SP_S)
        lb = W.make_label(label, "Secondary")
        lb.setFixedWidth(84)
        row.addWidget(lb)
        row.addWidget(field, stretch=1)
        holder = QWidget()
        holder.setLayout(row)
        return holder

    # ------------------------------- 页面切换 -------------------------------

    def _set_page(self, key):
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == key)
        page = self._pages.get(key)
        if page is not None:
            self._stack.setCurrentWidget(page)

    def current_page(self):
        w = self._stack.currentWidget()
        for k, p in self._pages.items():
            if p is w:
                return k
        return ""

    # ------------------------------- 数据推送 -------------------------------

    def set_server_status(self, text, state="idle"):
        self._srv_status.setText(text)
        color = {"ok": T.STATUS_ONLINE, "error": T.STATUS_ERROR,
                 "busy": T.STATUS_BUSY}.get(state, T.FG_SECONDARY)
        self._srv_status.setStyleSheet("color: %s;" % color)

    def set_net_status(self, text, state="idle"):
        self._net_status_label.setText(text)
        color = {"ok": T.STATUS_ONLINE, "error": T.STATUS_ERROR}.get(state, T.FG_TERTIARY)
        self._net_status_label.setStyleSheet("color: %s;" % color)

    def set_frp_status(self, text, running=False):
        self._frp_status.setText(text)
        self._frp_status.setStyleSheet(
            "color: %s;" % (T.STATUS_ONLINE if running else T.STATUS_OFFLINE))

    def set_perf_text(self, text):
        self._perf_var.setText(text)

    def set_public_addr(self, addr, force=False):
        """同步公网地址。正在编辑时不覆盖用户输入（对齐旧版 `_refresh` 的口径：
        用户正在输入时被后台轮询覆盖是很常见的"输一半就没了"投诉来源）。"""
        if not force and self._addr_var_label.hasFocus():
            return
        if self._addr_var_label.text() != addr:
            self._addr_var_label.setText(addr)

    def public_addr(self):
        return self._addr_var_label.text().strip()

    def set_room_name(self, name):
        if not self._room_name_edit.hasFocus():
            self._room_name_edit.setText(name or "")

    def room_name(self):
        return self._room_name_edit.text().strip()

    def set_clients(self, rows):
        """刷新已连接观看端。

        增量刷新（第 115 条/C4 同族）：行数与每行值都没变时完全不动——
        旧版每 500ms 全删全建，行选中丢失、滚动被拽回顶部、客户端多时可见闪烁。
        """
        n = len(rows)
        while len(self._client_rows) > n:
            row = self._client_rows.pop()
            row.setParent(None)
            row.deleteLater()
        while len(self._client_rows) < n:
            row = ClientRow(parent=self._clients_card)
            self._client_rows.append(row)

        layout = self._clients_card.body
        for row in self._client_rows:
            if row.parent() is not self._clients_card:
                row.setParent(self._clients_card)
            if layout.indexOf(row) < 0:
                layout.addWidget(row)

        for row, data in zip(self._client_rows, rows, strict=False):
            row.update_data(*data)
        self._clients_empty.setVisible(n == 0)

    def append_log(self, text):
        """追加一行日志并裁掉超出上限的旧行。

        旧版第 58 条：日志框只 insert 不删，多小时会话内存无上限增长。
        这里同样限制行数（MAX_LOG_LINES），而不是信任"会话不会太久"。
        """
        self._log_text.append(text)
        doc = self._log_text.document()
        if doc.blockCount() > MAX_LOG_LINES:
            cursor = self._log_text.textCursor()
            cursor.movePosition(cursor.MoveOperation.Start)
            for _ in range(doc.blockCount() - MAX_LOG_LINES):
                cursor.select(cursor.SelectionType.BlockUnderCursor)
                cursor.removeSelectedText()
                cursor.deleteChar()
            self._log_text.setTextCursor(cursor)
        self._log_count.setText("%d 行" % doc.blockCount())
        bar = self._log_text.verticalScrollBar()
        bar.setValue(bar.maximum())     # 自动跟到最新一行

    def set_status(self, text, error=False):
        self._status_var_label.setText(text)
        self._status_var_label.setStyleSheet(
            "color: %s;" % (T.STATUS_ERROR if error else T.FG_SECONDARY))

    def set_update_hint(self, msg):
        """更新提示：有新版时显示按钮，msg 为空时收起（对齐旧版 `_apply_update_hint`）。"""
        self._update_hint = msg or ""
        self._update_btn.setVisible(bool(self._update_hint))

    # ------------------------------- 取值 -------------------------------

    def transport_values(self):
        return {
            "listen_host": self._listen_edit.text().strip(),
            "fps": self._fps_edit.text().strip(),
            "jpeg_quality": self._quality_edit.text().strip(),
            "scale": self._scale_edit.text().strip(),
            "adaptive": self._adaptive_var.isChecked(),
            "auth_enabled": self._auth_var.isChecked(),
            "register_policy": self._reg_combo.currentText(),
            "update_check": self._update_check_var.isChecked(),
        }

    def capture_values(self):
        return {
            "monitor": self._monitor_combo.currentText(),
            "region": self._region_edit.text().strip(),
            "backend": self._backend_combo.currentText(),
        }

    def _on_reset_fullscreen(self):
        self._region_edit.clear()

    @staticmethod
    def fmt_uptime(seconds):
        """秒 → 人类可读时长（对齐旧版 `_fmt_uptime`，行为逐字一致）。"""
        seconds = int(seconds)
        if seconds < 60:
            return "%ds" % seconds
        if seconds < 3600:
            return "%dm%02ds" % (seconds // 60, seconds % 60)
        return "%dh%02dm" % (seconds // 3600, (seconds % 3600) // 60)

    @staticmethod
    def fmt_quality(fb, age_s):
        """观看体验列：未上报 / 已过期 / 有数据 三态（对齐旧版 `_fmt_quality`）。

        net-051：三种状态必须分得开，否则"我发得挺顺、他说卡"这类故障
        在表里看不出来。
        """
        if not fb:
            return "未上报"
        if age_s is not None and age_s > 10:
            return "已过期"
        parts = []
        rtt = fb.get("rtt_ms")
        if rtt:
            parts.append("%dms" % round(rtt))
        backlog = fb.get("backlog_ms")
        if backlog:
            parts.append("积压%d" % round(backlog))
        drop = fb.get("drop_pct")
        if drop:
            parts.append("丢%.1f%%" % drop)
        return " ".join(parts) if parts else "正常"
