# -*- coding: utf-8 -*-
"""对话框与不抢焦点悬浮通知：登录注册、邀请码快加、账号管理、关于页与共享邀请条。"""

from __future__ import annotations

import concurrent.futures
from collections.abc import Callable, Iterable

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent, QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from cooppeek.core.constants import APP_NAME, APP_VERSION, PROTOCOL_VERSION
from cooppeek.core.logging import get_logger
from cooppeek.core.update import ReleaseInfo, open_url
from cooppeek.core.win32 import canonical_addr
from cooppeek.protocol.auth import AccountStore
from cooppeek.protocol.invite import INVITE_PREFIX, InviteError, _clean, parse_invite
from cooppeek.protocol.tls import format_fingerprint
from cooppeek.ui import tokens as T
from cooppeek.ui.share_picker import (
    SharePickerDialog as SharePickerDialog,
)
from cooppeek.ui.share_picker import (
    ShareSelection as ShareSelection,
)
from cooppeek.ui.widgets import (
    FocusGuard,
    LabeledField,
    PillBadge,
    ToggleSwitch,
    ValidationBanner,
    bind_accessible_label,
    confirm_plain_question,
    get_announcer,
    plain_label,
)
from cooppeek.viewer.hotkeys import HOTKEY_ACTION_LABELS, HOTKEY_SPECS


class LoginDialog(QDialog):
    """v3.0 登录 / 注册模态框：内联校验与错误提示条，无多级弹窗打扰。"""

    def __init__(
        self,
        channel_name: str,
        addr: str,
        *,
        initial_user: str = "",
        error_text: str = "",
        initial_mode: str = "login",
        allow_register: bool = True,
        register_reason: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("频道认证 · %s" % channel_name)
        self.setMinimumWidth(380)
        self.result_creds: tuple[str, str, str] | None = None
        self._allow_register = bool(allow_register)
        self._register_reason = (
            "".join(
                ch
                for ch in register_reason.replace("\r", " ").replace("\n", " ")
                if ch.isprintable()
            ).strip()
            if isinstance(register_reason, str)
            else ""
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        hdr = plain_label("连接到 %s" % channel_name, self, role="title")
        lay.addWidget(hdr)

        sub = plain_label(addr, self, role="mono")
        lay.addWidget(sub)

        self._err = ValidationBanner(self)
        lay.addWidget(self._err)

        self._tabs = QTabWidget(self)
        login_tab = QWidget(self)
        login_tab.setProperty("role", "tab-body")
        self._login_user = QLineEdit(initial_user, login_tab)
        self._login_user.setPlaceholderText("输入用户名")
        self._login_pwd = QLineEdit(login_tab)
        self._login_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self._login_pwd.setPlaceholderText("输入密码")

        ll = QVBoxLayout(login_tab)
        ll.setContentsMargins(14, 14, 14, 14)
        ll.setSpacing(8)
        ll.addWidget(
            bind_accessible_label(
                "用户名",
                self._login_user,
                description="输入已授权观看账号的用户名",
                parent=login_tab,
            )
        )
        ll.addWidget(self._login_user)
        ll.addWidget(
            bind_accessible_label(
                "密码",
                self._login_pwd,
                description="输入对应账号的登录密码",
                parent=login_tab,
            )
        )
        ll.addWidget(self._login_pwd)
        self._tabs.addTab(login_tab, "登录")

        reg_tab = QWidget(self)
        reg_tab.setProperty("role", "tab-body")
        self._reg_user = QLineEdit(initial_user, reg_tab)
        self._reg_user.setPlaceholderText("设置新用户名（1~32 字符）")
        self._reg_pwd = QLineEdit(reg_tab)
        self._reg_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        self._reg_pwd.setPlaceholderText("设置密码")
        self._reg_pwd2 = QLineEdit(reg_tab)
        self._reg_pwd2.setEchoMode(QLineEdit.EchoMode.Password)
        self._reg_pwd2.setPlaceholderText("再次确认密码")

        rl = QVBoxLayout(reg_tab)
        rl.setContentsMargins(14, 14, 14, 14)
        rl.setSpacing(8)
        rl.addWidget(
            bind_accessible_label(
                "用户名",
                self._reg_user,
                description="设置新用户名（1~32 字符）",
                parent=reg_tab,
            )
        )
        rl.addWidget(self._reg_user)
        rl.addWidget(
            bind_accessible_label(
                "密码",
                self._reg_pwd,
                description="设置新账号登录密码",
                parent=reg_tab,
            )
        )
        rl.addWidget(self._reg_pwd)
        rl.addWidget(
            bind_accessible_label(
                "确认密码",
                self._reg_pwd2,
                description="再次输入密码以确认一致",
                parent=reg_tab,
            )
        )
        rl.addWidget(self._reg_pwd2)
        self._tabs.addTab(reg_tab, "注册新账号")
        lay.addWidget(self._tabs)

        self._register_note = plain_label("", self, role="muted", word_wrap=True)
        self._register_note.setVisible(False)
        lay.addWidget(self._register_note)

        if not self._allow_register:
            note = self._register_reason or "服务端已关闭自助注册，请联系共享端添加账户"
            self._tabs.setTabEnabled(1, False)
            self._tabs.setTabToolTip(1, note)
            self._register_note.setText(note)
            self._register_note.setVisible(True)
            active_tab_idx = 0
        else:
            active_tab_idx = 1 if initial_mode == "register" else 0
        self._tabs.setCurrentIndex(active_tab_idx)

        if error_text:
            err_target = self._reg_user if active_tab_idx == 1 else self._login_user
            self._err.show_error(error_text, target=err_target, focus_target=False)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton("取消", self)
        cancel.clicked.connect(self.reject)
        ok = QPushButton("继续连接", self)
        ok.setProperty("variant", "primary")
        ok.setDefault(True)
        ok.clicked.connect(self._on_submit)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        lay.addLayout(btns)

    def _show_error(self, msg: str, *, target: QWidget | None = None) -> None:
        self._err.show_error(msg, target=target)

    def _on_submit(self) -> None:
        if self._tabs.currentIndex() == 0:
            user = self._login_user.text().strip()
            pwd = self._login_pwd.text()
            if not user:
                self._show_error("用户名不能为空，请输入用户名", target=self._login_user)
                return
            if not pwd:
                self._show_error("密码不能为空，请输入密码", target=self._login_pwd)
                return
            self._err.clear_message()
            self.result_creds = ("login", user, pwd)
            self.accept()
            return

        if not self._allow_register:
            self._tabs.setCurrentIndex(0)
            self._show_error(
                self._register_reason or "服务端已关闭自助注册，请联系共享端添加账户",
                target=self._login_user,
            )
            return

        user = self._reg_user.text().strip()
        pwd = self._reg_pwd.text()
        pwd2 = self._reg_pwd2.text()
        if not user:
            self._show_error("用户名不能为空，请设置新用户名", target=self._reg_user)
            return
        if not pwd:
            self._show_error("密码不能为空，请设置密码", target=self._reg_pwd)
            return
        if not pwd2:
            self._show_error("确认密码不能为空，请再次输入密码", target=self._reg_pwd2)
            return
        if pwd != pwd2:
            self._show_error("确认密码与密码不一致，请重新输入", target=self._reg_pwd2)
            return
        self._err.clear_message()
        self.result_creds = ("register", user, pwd)
        self.accept()


class QuickJoinDialog(QDialog):
    """快速加入房间弹窗：支持粘贴 `CP3:` 邀请码即时解析，也支持直接输入 `主机:端口`。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        existing_addrs: Iterable[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("加入房间 / 添加频道")
        self.setMinimumWidth(440)
        self.result_channel: tuple[str, str] | None = None
        self.result_cert_fp = ""
        self._existing_addrs: set[str] = set()
        if existing_addrs is not None:
            for item in existing_addrs:
                try:
                    self._existing_addrs.add(canonical_addr(_clean(item)))
                except ValueError:
                    continue

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        title = plain_label("加入队友房间", self, role="title")
        lay.addWidget(title)

        hint = plain_label(
            "粘贴房主分享的 CP3: 邀请码，或直接填写服务器地址（如 frp.example.com:20001）。",
            self,
            role="muted",
            word_wrap=True,
        )
        lay.addWidget(hint)

        self._input = QLineEdit(self)
        self._input.setPlaceholderText("粘贴 CP3:xxxx 或输入 host:port")
        self._input.textChanged.connect(self._on_input_changed)
        lay.addWidget(
            bind_accessible_label(
                "邀请码或地址",
                self._input,
                description="粘贴房主分享的 CP3: 邀请码，或直接填写服务器地址（如 frp.example.com:20001）",
                parent=self,
            )
        )
        lay.addWidget(self._input)

        self._preview = plain_label("", self, role="mono")
        self._preview.setAccessibleName("邀请码解析预览")
        self._preview.setVisible(False)
        lay.addWidget(self._preview)

        self._name = QLineEdit(self)
        self._name.setPlaceholderText("如：周末开黑小队")
        lay.addWidget(
            bind_accessible_label(
                "频道备注名（可选）",
                self._name,
                description="可选显示名称，如：周末开黑小队",
                parent=self,
            )
        )
        lay.addWidget(self._name)

        self._err = ValidationBanner(self)
        lay.addWidget(self._err)

        row = QHBoxLayout()
        paste_btn = QPushButton("从剪贴板粘贴", self)
        paste_btn.clicked.connect(self._paste_clipboard)
        row.addWidget(paste_btn)
        row.addStretch(1)
        cancel = QPushButton("取消", self)
        cancel.clicked.connect(self.reject)
        ok = QPushButton("加入频道", self)
        ok.setProperty("variant", "primary")
        ok.setDefault(True)
        ok.clicked.connect(self._on_submit)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)

    def _paste_clipboard(self) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None:
            txt = _clean(cb.text() or "")
            if txt:
                self._input.setText(txt)

    def _on_input_changed(self, text: str) -> None:
        self._err.clear_message()
        raw = _clean(text)
        if not raw:
            self._preview.setVisible(False)
            return
        if raw.upper().startswith(INVITE_PREFIX):
            try:
                info = parse_invite(raw)
            except InviteError as exc:
                msg = "邀请码格式待核对：%s" % exc
                self._preview.setText(msg)
                self._preview.setVisible(True)
                get_announcer().announce(self._preview, msg, urgency="polite")
                return
            room_hint = info.room_name or info.display_name
            msg = "已解析邀请码 → 地址 %s%s%s" % (
                info.addr,
                (" · 房间 " + room_hint) if room_hint else "",
                " · TLS 指纹已固定" if info.cert_fp else "",
            )
            self._preview.setText(msg)
            self._preview.setVisible(True)
            get_announcer().announce(self._preview, msg, urgency="polite")
            if room_hint and not self._name.text().strip():
                self._name.setText(room_hint)
        else:
            self._preview.setVisible(False)

    def _on_submit(self) -> None:
        raw = _clean(self._input.text())
        if not raw:
            self._err.show_error(
                "邀请码或地址不能为空，请粘贴邀请码或填写服务器地址",
                target=self._input,
            )
            return
        addr = raw
        room = ""
        cert_fp = ""
        if raw.upper().startswith(INVITE_PREFIX):
            try:
                info = parse_invite(raw)
            except InviteError as exc:
                self._err.show_error("邀请码或地址无效：%s" % exc, target=self._input)
                return
            addr = info.addr
            room = info.room_name or info.display_name
            cert_fp = info.cert_fp
            canon = addr
        else:
            try:
                canon = canonical_addr(raw)
            except ValueError as exc:
                self._err.show_error("服务器地址无效：%s" % exc, target=self._input)
                return
            addr = canon
        if canon in self._existing_addrs:
            self._err.show_error("频道地址已存在：%s" % addr, target=self._input)
            return
        self._err.clear_message()
        name = self._name.text().strip() or room or addr
        self.result_channel = (name, addr)
        self.result_cert_fp = cert_fp
        self.accept()


def _safe_format_fp(fp: str) -> str:
    """安全格式化 SHA-256 指纹：合法值输出大写冒号分组，非法值原样显示以避免弹窗崩溃。"""
    raw = (fp or "").strip()
    if not raw:
        return ""
    try:
        return format_fingerprint(raw)
    except ValueError:
        return raw


def _wrap_fp_display(formatted_fp: str) -> str:
    """将 32 字节冒号分组 SHA-256 指纹拆为对称两行展示，防止无空格长串在 QLabel 中被水平裁切。"""
    parts = formatted_fp.split(":")
    if len(parts) == 32:
        return ":".join(parts[:16]) + "\n" + ":".join(parts[16:])
    return formatted_fp


class CertConfirmDialog(QDialog):
    """主机 TLS 证书指纹确认对话框：支持首次手工连接（TOFU）与证书变更双指纹对比模式。"""

    def __init__(
        self,
        channel_name: str,
        addr: str,
        fingerprint: str,
        *,
        previous_fingerprint: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._is_pin_mismatch = bool((previous_fingerprint or "").strip())
        self._formatted_new_fp = _safe_format_fp(fingerprint)
        self._formatted_old_fp = _safe_format_fp(previous_fingerprint)

        self.setWindowTitle("主机 TLS 证书已变更" if self._is_pin_mismatch else "确认主机 TLS 证书")
        self.setMinimumWidth(520 if self._is_pin_mismatch else 480)
        self.setModal(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(12)

        hdr_col = QVBoxLayout()
        hdr_col.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_text = "主机 TLS 证书已变更" if self._is_pin_mismatch else "首次连接主机证书确认"
        title_lbl = plain_label(title_text, self, role="title")
        title_row.addWidget(title_lbl)
        if self._is_pin_mismatch:
            badge = PillBadge("待核对", tone="busy", show_tone_marker=True, parent=self)
            title_row.addWidget(badge)
        title_row.addStretch(1)
        hdr_col.addLayout(title_row)

        sub_text = "%s · %s" % (addr, channel_name) if channel_name else addr
        hdr_col.addWidget(plain_label(sub_text, self, role="muted"))
        lay.addLayout(hdr_col)

        if self._is_pin_mismatch:
            warn_text = (
                "检测到远程主机的 TLS 证书指纹与本地已固定记录不一致。"
                "请与房主确认其 Host Console 中显示的最新 SHA-256 指纹，核对无误后再更新信任。"
            )
        else:
            warn_text = (
                "频道「%s」（%s）未提供邀请码固定指纹。"
                "请与房主核对以下 SHA-256 证书指纹，确认后再信任并固定：" % (channel_name, addr)
            )
        lay.addWidget(plain_label(warn_text, self, role="muted", word_wrap=True))

        self._old_fp_label: QWidget | None = None
        if self._is_pin_mismatch:
            old_cap = plain_label("已固定指纹（旧）", self, role="section-cap")
            lay.addWidget(old_cap)
            old_box, self._old_fp_label = self._build_fp_box(
                self._formatted_old_fp,
                highlight=False,
                copy_a11y="复制旧指纹",
            )
            lay.addWidget(old_box)

            new_hdr = QHBoxLayout()
            new_hdr.setSpacing(8)
            new_cap = plain_label("新主机指纹（当前）", self, role="section-cap")
            new_cap.setStyleSheet(f"color: {T.STATUS_BUSY}; font-weight: 700;")
            new_hint = plain_label("待核对", self, role="hint")
            new_hint.setStyleSheet(f"color: {T.STATUS_BUSY}; font-weight: 600;")
            new_hdr.addWidget(new_cap)
            new_hdr.addStretch(1)
            new_hdr.addWidget(new_hint)
            lay.addLayout(new_hdr)

        new_box, self._new_fp_label = self._build_fp_box(
            self._formatted_new_fp,
            highlight=self._is_pin_mismatch,
            copy_a11y="复制新指纹" if self._is_pin_mismatch else "复制主机指纹",
        )
        lay.addWidget(new_box)

        row = QHBoxLayout()
        row.setSpacing(10)
        row.addStretch(1)
        self.reject_btn = QPushButton("拒绝连接", self)
        self.reject_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reject_btn.setAutoDefault(False)
        self.reject_btn.clicked.connect(self.reject)
        self.trust_btn = QPushButton(
            "信任新证书并更新固定" if self._is_pin_mismatch else "信任并固定",
            self,
        )
        self.trust_btn.setProperty("variant", "primary")
        self.trust_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.trust_btn.setDefault(True)
        self.trust_btn.clicked.connect(self.accept)
        row.addWidget(self.reject_btn)
        row.addWidget(self.trust_btn)
        lay.addLayout(row)

    def _build_fp_box(
        self,
        formatted_fp: str,
        *,
        highlight: bool,
        copy_a11y: str,
    ) -> tuple[QFrame, QWidget]:
        box = QFrame(self)
        box.setProperty("role", "fp-box-highlight" if highlight else "fp-box")
        box_lay = QHBoxLayout(box)
        box_lay.setContentsMargins(12, 10, 10, 10)
        box_lay.setSpacing(10)

        fp_lbl = plain_label(_wrap_fp_display(formatted_fp), box, role="mono", word_wrap=True)
        fp_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if highlight:
            fp_lbl.setStyleSheet(f"color: {T.FG_PRIMARY};")
        box_lay.addWidget(fp_lbl, 1)

        copy_btn = QPushButton("复制", box)
        copy_btn.setProperty("variant", "ghost")
        copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        copy_btn.setAutoDefault(False)
        copy_btn.setDefault(False)
        copy_btn.setAccessibleName(copy_a11y)
        copy_btn.clicked.connect(lambda _c=False, text=formatted_fp: self._copy_fp(text))
        box_lay.addWidget(copy_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        return box, fp_lbl

    def _copy_fp(self, text: str) -> None:
        if not text:
            return
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            get_announcer().announce(self, "已复制 SHA-256 证书指纹", urgency="polite")


class AccountsDialog(QDialog):
    """共享端账户准入管理弹窗（将 PBKDF2 派生与写盘卸载至单工作线程）。"""

    sig_add_done = Signal(str, bool, str)
    sig_delete_done = Signal(str, bool, str)

    def __init__(
        self,
        store: AccountStore,
        parent: QWidget | None = None,
        *,
        on_account_deleted: Callable[[str], int | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._on_account_deleted = on_account_deleted
        self._closed = False
        self._busy = False
        self._pending_delete_row: int | None = None
        self._worker_shutdown = False
        self._worker_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cooppeek-accounts-ui",
        )
        # 预热单工作线程，避免首次点击添加/删除时在主线程承担 OS 线程创建耗时
        self._worker_pool.submit(lambda: None)
        self.setWindowTitle("账户管理")
        self.setMinimumSize(460, 380)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        self._list = QListWidget(self)
        hdr = bind_accessible_label(
            "已授权观看账号",
            self._list,
            description="已获准连接此共享端的观看者账号列表",
            role="title",
            parent=self,
        )
        lay.addWidget(hdr)
        lay.addWidget(self._list, 1)

        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self._user_in = QLineEdit(self)
        self._user_in.setPlaceholderText("输入新用户名")
        self._pwd_in = QLineEdit(self)
        self._pwd_in.setEchoMode(QLineEdit.EchoMode.Password)
        self._pwd_in.setPlaceholderText("输入登录密码")
        user_field = LabeledField(
            "用户名",
            self._user_in,
            description="新增授权观看账号的用户名",
            parent=self,
        )
        pwd_field = LabeledField(
            "密码",
            self._pwd_in,
            description="新增授权观看账号的登录密码",
            parent=self,
        )
        self._add_btn = QPushButton("添加", self)
        self._add_btn.setProperty("variant", "primary")
        self._add_btn.clicked.connect(self._on_add)
        add_row.addWidget(user_field, 1)
        add_row.addWidget(pwd_field, 1)
        add_row.addWidget(self._add_btn, 0, Qt.AlignmentFlag.AlignBottom)
        lay.addLayout(add_row)

        self._msg = ValidationBanner(self)
        lay.addWidget(self._msg)

        foot = QHBoxLayout()
        self._del_btn = QPushButton("删除选中账号", self)
        self._del_btn.setProperty("variant", "danger")
        self._del_btn.clicked.connect(self._on_delete)
        close_btn = QPushButton("完成", self)
        close_btn.clicked.connect(self.accept)
        self._close_btn = close_btn
        foot.addWidget(self._del_btn)
        foot.addStretch(1)
        foot.addWidget(close_btn)
        lay.addLayout(foot)

        self._focus_guard = FocusGuard(
            self,
            default_fallbacks=lambda: [self._list, self._user_in, self._close_btn],
        )

        self.sig_add_done.connect(self._on_add_done, Qt.ConnectionType.QueuedConnection)
        self.sig_delete_done.connect(self._on_delete_done, Qt.ConnectionType.QueuedConnection)

        self.refresh()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        if busy:
            self._focus_guard.safe_set_enabled(
                self._add_btn,
                False,
                (self._list, self._user_in, self._close_btn),
            )
            self._focus_guard.safe_set_enabled(
                self._del_btn,
                False,
                (self._list, self._close_btn, self._user_in),
            )
        else:
            self._focus_guard.safe_set_enabled(self._add_btn, True)
            self._focus_guard.safe_set_enabled(self._del_btn, True)

    def _shutdown_worker(self) -> None:
        self._closed = True
        if self._worker_shutdown:
            return
        self._worker_shutdown = True
        self._worker_pool.shutdown(wait=True, cancel_futures=False)

    def refresh(
        self,
        *,
        select_row: int | None = None,
        restore_focus: bool = False,
    ) -> None:
        prev_row = self._list.currentRow()
        prev_item = self._list.currentItem()
        prev_user = (
            str(prev_item.data(Qt.ItemDataRole.UserRole) or "") if prev_item is not None else ""
        )
        self._list.clear()
        matched_row = -1
        for idx, (user, created, last_login) in enumerate(self._store.list_users()):
            sub = "创建 %s · 最近登录 %s" % (created or "-", last_login or "从未")
            item = QListWidgetItem("%s   (%s)" % (user, sub))
            item.setData(Qt.ItemDataRole.UserRole, user)
            self._list.addItem(item)
            if prev_user and user == prev_user:
                matched_row = idx

        count = self._list.count()
        if count > 0:
            if select_row is not None:
                target_row = max(0, min(select_row, count - 1))
                self._list.setCurrentRow(target_row)
            elif matched_row >= 0:
                self._list.setCurrentRow(matched_row)
            elif prev_row >= 0:
                self._list.setCurrentRow(min(prev_row, count - 1))
            if restore_focus:
                self._list.setFocus(Qt.FocusReason.OtherFocusReason)
        elif restore_focus:
            self._user_in.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_add(self) -> None:
        if self._busy or self._closed:
            return
        user = self._user_in.text().strip()
        pwd = self._pwd_in.text()
        if not user:
            self._msg.show_error("用户名不能为空，请输入用户名", target=self._user_in)
            return
        if not pwd:
            self._msg.show_error("密码不能为空，请输入密码", target=self._pwd_in)
            return
        self._set_busy(True)

        def _work() -> None:
            ok = False
            msg = ""
            try:
                ok, msg = self._store.register(user, pwd)
            except Exception as exc:
                ok = False
                msg = str(exc)
            if not self._closed:
                try:
                    self.sig_add_done.emit(user, ok, msg)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._set_busy(False)

    def _on_add_done(self, user: str, ok: bool, msg: str) -> None:
        if self._closed:
            return
        self._set_busy(False)
        if ok:
            self._user_in.clear()
            self._pwd_in.clear()
            self.refresh()
            self._msg.show_success("账号「%s」已添加：%s" % (user, msg))
            return
        target = self._pwd_in if "密码" in msg else self._user_in
        field_name = "密码" if target is self._pwd_in else "用户名"
        self._msg.show_error("添加账号失败（%s）：%s" % (field_name, msg), target=target)

    def _on_delete(self) -> None:
        if self._busy or self._closed:
            return
        item = self._list.currentItem()
        if item is None:
            self._msg.show_error("账号列表未选中账号，请先选择要删除的账号", target=self._list)
            return
        user = str(item.data(Qt.ItemDataRole.UserRole) or "")
        reply = confirm_plain_question(
            self,
            "确认删除账号",
            "确定要永久删除已授权账号「%s」吗？删除后将立即断开该账号的在线连接，且无法继续登录。"
            % user,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._pending_delete_row = self._list.currentRow()
        self._set_busy(True)

        def _work() -> None:
            ok = False
            msg = ""
            try:
                ok, msg = self._store.remove(user)
                if ok and self._on_account_deleted is not None:
                    try:
                        dropped = self._on_account_deleted(user)
                        if isinstance(dropped, int) and dropped > 0:
                            msg = "%s（已断开 %d 个在线连接）" % (msg, dropped)
                    except Exception as exc:
                        get_logger().warning("删除账号「%s」后断开在线会话失败: %s", user, exc)
            except Exception as exc:
                ok = False
                msg = str(exc)
            if not self._closed:
                try:
                    self.sig_delete_done.emit(user, ok, msg)
                except RuntimeError:
                    pass

        try:
            self._worker_pool.submit(_work)
        except RuntimeError:
            self._pending_delete_row = None
            self._set_busy(False)

    def _on_delete_done(self, user: str, ok: bool, msg: str) -> None:
        if self._closed:
            return
        deleted_row = self._pending_delete_row
        self._pending_delete_row = None
        self._set_busy(False)
        if ok:
            self.refresh(
                select_row=0 if deleted_row is None else deleted_row,
                restore_focus=True,
            )
            self._msg.show_success("已删除账号「%s」：%s" % (user, msg))
            return
        self._msg.show_error("删除账号「%s」失败：%s" % (user, msg), target=self._list)

    def done(self, r: int) -> None:
        self._shutdown_worker()
        super().done(r)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._shutdown_worker()
        super().closeEvent(event)


class AboutDialog(QDialog):
    """关于对话框：展示 v3.0 版本、协议号、更新设置与受控外链。"""

    sig_update_check_done = Signal(object)

    def __init__(
        self,
        version: str = APP_VERSION,
        links: list[tuple[str, str]] | None = None,
        parent: QWidget | None = None,
        *,
        auto_update_enabled: bool | None = None,
        on_auto_update_toggled: Callable[[bool], None] | None = None,
        on_check_update: Callable[[Callable[[ReleaseInfo], None]], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("关于 %s" % APP_NAME)
        self.setMinimumWidth(420)
        self._version = version
        self._closed = False
        self._check_in_flight = False
        self._on_check_update = on_check_update
        self._auto_update_switch: ToggleSwitch | None = None
        self._check_update_btn: QPushButton | None = None
        self._update_status_lbl = plain_label("", self, role="muted", word_wrap=True)
        self._update_status_lbl.setVisible(False)
        self.sig_update_check_done.connect(
            self._on_update_check_done, Qt.ConnectionType.QueuedConnection
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(12)

        top = QHBoxLayout()
        title = plain_label(APP_NAME, self, role="display")
        ver = PillBadge("v%s" % version, tone="accent", parent=self)
        top.addWidget(title)
        top.addWidget(ver)
        top.addStretch(1)
        lay.addLayout(top)

        desc = plain_label(
            "面向局域网与联机开黑小队的超低延迟实时画面共享工具。"
            "支持硬件编码 H.264/HEVC、多视角实时切换、鼠标穿透置顶悬浮窗与挑战-应答认证。",
            self,
            role="muted",
            word_wrap=True,
        )
        lay.addWidget(desc)

        proto = plain_label(
            "协议版本：CoopPeek v%d.%d（CP03 纯挑战应答 · 零拷贝中继）"
            % (PROTOCOL_VERSION[0], PROTOCOL_VERSION[1]),
            self,
            role="mono",
        )
        lay.addWidget(proto)

        hk_card = QFrame(self)
        hk_card.setProperty("role", "card")
        hk_lay = QVBoxLayout(hk_card)
        hk_lay.setContentsMargins(14, 10, 14, 12)
        hk_lay.setSpacing(6)
        hk_lay.addWidget(plain_label("全局快捷键（观看端）", hk_card, role="section-cap"))

        hk_grid = QGridLayout()
        hk_grid.setContentsMargins(0, 2, 0, 0)
        hk_grid.setHorizontalSpacing(16)
        hk_grid.setVerticalSpacing(4)
        for row_idx, (_hk_id, _mods, _vk, key_label, action) in enumerate(HOTKEY_SPECS):
            key_lbl = plain_label(key_label, hk_card, role="mono")
            desc_lbl = plain_label(
                HOTKEY_ACTION_LABELS.get(action, action),
                hk_card,
                role="muted",
            )
            hk_grid.addWidget(key_lbl, row_idx, 0, Qt.AlignmentFlag.AlignLeft)
            hk_grid.addWidget(desc_lbl, row_idx, 1, Qt.AlignmentFlag.AlignLeft)
        hk_grid.setColumnStretch(1, 1)
        hk_lay.addLayout(hk_grid)
        lay.addWidget(hk_card)

        if auto_update_enabled is not None or on_check_update is not None:
            div = QFrame(self)
            div.setProperty("role", "divider")
            lay.addWidget(div)

            upd_row = QHBoxLayout()
            upd_row.setSpacing(10)
            if auto_update_enabled is not None:
                sw = ToggleSwitch("启动时自动检查 GitHub 新版本", self)
                sw.setChecked(bool(auto_update_enabled))
                sw.setAccessibleName("启动时自动检查 GitHub 新版本")
                if on_auto_update_toggled is not None:
                    sw.toggled.connect(on_auto_update_toggled)
                self._auto_update_switch = sw
                upd_row.addWidget(sw, 1)
            else:
                upd_row.addStretch(1)

            if on_check_update is not None:
                chk_btn = QPushButton("立即检查更新", self)
                chk_btn.setProperty("variant", "ghost")
                chk_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                chk_btn.clicked.connect(self._on_check_update_clicked)
                self._check_update_btn = chk_btn
                upd_row.addWidget(chk_btn)

            lay.addLayout(upd_row)
            lay.addWidget(self._update_status_lbl)

        link_row = QHBoxLayout()
        link_row.setSpacing(8)
        for label, url in links or []:
            btn = QPushButton(label, self)
            btn.setProperty("variant", "pill")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, u=url: open_url(u))
            link_row.addWidget(btn)
        link_row.addStretch(1)
        lay.addLayout(link_row)

        foot = QHBoxLayout()
        foot.addStretch(1)
        close_btn = QPushButton("关闭", self)
        close_btn.setProperty("variant", "primary")
        close_btn.clicked.connect(self.accept)
        self._close_btn = close_btn
        foot.addWidget(close_btn)
        lay.addLayout(foot)

        self._focus_guard = FocusGuard(
            self,
            default_fallbacks=lambda: [self._auto_update_switch, self._close_btn],
        )

    def _on_check_update_clicked(self) -> None:
        if self._check_in_flight or self._closed or self._on_check_update is None:
            return
        self._check_in_flight = True
        if self._check_update_btn is not None:
            self._focus_guard.safe_set_enabled(
                self._check_update_btn,
                False,
                (self._auto_update_switch, self._close_btn),
            )
            self._check_update_btn.setText("正在检查…")
        self._update_status_lbl.setText("正在检查 GitHub Releases…")
        self._update_status_lbl.setVisible(True)

        def _deliver(info: ReleaseInfo) -> None:
            if self._closed:
                return
            try:
                self.sig_update_check_done.emit(info)
            except RuntimeError:
                pass

        try:
            submitted = bool(self._on_check_update(_deliver))
        except Exception:
            submitted = False
        if not submitted:
            self._check_in_flight = False
            if self._check_update_btn is not None:
                self._check_update_btn.setEnabled(True)
                self._check_update_btn.setText("立即检查更新")
            self._update_status_lbl.setText("已有更新检查正在进行或暂不可用，请稍后重试")
            self._update_status_lbl.setVisible(True)

    def _on_update_check_done(self, info: object) -> None:
        self._check_in_flight = False
        if self._closed:
            return
        if self._check_update_btn is not None:
            self._check_update_btn.setEnabled(True)
            self._check_update_btn.setText("立即检查更新")
        data = info if isinstance(info, dict) else {}
        if data.get("update"):
            tag = str(data.get("tag") or data.get("version") or "")
            self._update_status_lbl.setText("发现新版本 %s，可点击下方「GitHub 发布页」下载" % tag)
        elif data.get("source") == "releases":
            cur = str(data.get("current") or self._version)
            self._update_status_lbl.setText("当前已是最新版本（v%s）" % cur)
        else:
            self._update_status_lbl.setText("无法连接 GitHub Releases，请检查网络或稍后重试")
        self._update_status_lbl.setVisible(True)

    def done(self, r: int) -> None:
        self._closed = True
        super().done(r)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closed = True
        super().closeEvent(event)


class ShareInviteToast(QWidget):
    """不抢游戏焦点的右上角共享邀请条（WA_ShowWithoutActivating）。"""

    def __init__(
        self,
        requester: str,
        channel_name: str,
        on_accept: Callable[[], None],
        on_decline: Callable[[], None],
        on_closed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(None)
        self._on_closed = on_closed
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setFixedWidth(340)
        self._announce_text = "队友请求看你的画面：%s 在频道「%s」中邀请你开启屏幕共享。" % (
            requester,
            channel_name,
        )
        self.setAccessibleName(self._announce_text)

        card = QFrame(self)
        card.setProperty("role", "card")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(card)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        hdr = plain_label("队友请求看你的画面", card, role="heading")
        lay.addWidget(hdr)

        body = plain_label(
            "%s 在频道「%s」中邀请你开启屏幕共享。" % (requester, channel_name),
            card,
            role="muted",
            word_wrap=True,
        )
        lay.addWidget(body)

        row = QHBoxLayout()
        row.addStretch(1)

        def _decline() -> None:
            on_decline()
            self.close()

        def _accept() -> None:
            on_accept()
            self.close()

        self.decline_btn = QPushButton("暂不", card)
        self.decline_btn.clicked.connect(_decline)
        self.accept_btn = QPushButton("开启共享", card)
        self.accept_btn.setProperty("variant", "primary")
        self.accept_btn.clicked.connect(_accept)
        row.addWidget(self.decline_btn)
        row.addWidget(self.accept_btn)
        lay.addLayout(row)

    def close_silently(self) -> None:
        """仅关闭悬浮通知条而不触发关闭回调（用于超时自动隐藏或内部清理，保留或同步横幅状态）。"""
        self._on_closed = None
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        cb = self._on_closed
        self._on_closed = None
        if cb is not None:
            cb()
        super().closeEvent(event)

    def move_to_corner(self, *, top_offset: int = 16, right_offset: int = 16) -> None:
        """按指定的右上角偏移定位通知条，供多条邀请自上而下纵向堆叠与重排使用。"""
        self.adjustSize()
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            w = max(self.width(), self.sizeHint().width())
            h = max(self.height(), self.sizeHint().height())
            x = max(geo.left() + 16, geo.right() - w - right_offset)
            max_y = max(geo.top() + 16, geo.bottom() - h - 16)
            y = min(max(geo.top() + 16, geo.top() + top_offset), max_y)
            self.move(x, y)

    def show_corner(
        self,
        *,
        top_offset: int = 16,
        right_offset: int = 16,
        announce: bool = True,
    ) -> None:
        self.move_to_corner(top_offset=top_offset, right_offset=right_offset)
        self.show()
        if announce:
            get_announcer().announce(self, self._announce_text, urgency="polite")
