# -*- coding: utf-8 -*-
"""异步屏幕共享状态控制器与统一共享邀请通知管理器。"""

from __future__ import annotations

import concurrent.futures
import functools
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from cooppeek.ui.dialogs import ShareInviteToast
from cooppeek.ui.viewer_panel import ViewerPanelWindow
from cooppeek.viewer.channel import Channel


def _channel_is_sharing(ch: object) -> bool:
    """严格判定频道是否处于活跃共享态（兼容 MagicMock 替身，避免误将未配置 mock 当作已共享）。"""
    return getattr(ch, "share_enabled", False) is True and getattr(ch, "share_alive", False) is True


class AsyncShareController(QObject):
    """在后台线程执行 Channel.set_share 并通过队列信号回投 `(channel, request_id, ok, msg)`。"""

    sig_result = Signal(object, int, bool, str)

    def __init__(
        self,
        worker_pool: concurrent.futures.ThreadPoolExecutor,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._pool = worker_pool
        self._lock = threading.Lock()
        self._shutting_down = False
        self._next_req_id = 0
        # ch_id -> 当前在途 request_id
        self._in_flight: dict[int, int] = {}
        # ch_id -> 最新发出的 request_id（用于识别滞后结果）
        self._latest_req_id: dict[int, int] = {}
        # request_id -> (ch_id, target_enabled, requester, switching)
        self._req_meta: dict[int, tuple[int, bool, str, bool]] = {}

    def request_share(
        self,
        ch: Channel,
        enabled: bool,
        *,
        requester: str = "",
        share_config: dict[str, Any] | None = None,
    ) -> int | None:
        """提交异步共享启停请求；若该频道已有在途请求则忽略重复点击并返回 None。"""
        want = bool(enabled)
        ch_id = id(ch)
        with self._lock:
            if self._shutting_down or ch_id in self._in_flight:
                return None
            self._next_req_id += 1
            req_id = self._next_req_id
            self._in_flight[ch_id] = req_id
            self._latest_req_id[ch_id] = req_id
            self._req_meta[req_id] = (ch_id, want, requester, False)

        cfg_copy = dict(share_config) if isinstance(share_config, dict) else None

        def _work() -> None:
            ok = False
            msg = ""
            try:
                if want and cfg_copy is not None and hasattr(ch, "set_share_config"):
                    ch.set_share_config(cfg_copy)
                res: Any = ch.set_share(want)
                if isinstance(res, tuple) and len(res) == 2:
                    ok, msg = bool(res[0]), str(res[1])
                else:
                    ok, msg = True, ""
            except Exception as exc:
                ok, msg = False, "切换屏幕共享失败：%s" % exc
            self._emit_result(ch, req_id, ok, msg)

        try:
            self._pool.submit(_work)
        except RuntimeError:
            with self._lock:
                if self._in_flight.get(ch_id) == req_id:
                    self._in_flight.pop(ch_id, None)
                self._req_meta.pop(req_id, None)
            return None
        return req_id

    def request_switch_share(
        self,
        ch: Channel,
        share_config: dict[str, Any] | None,
    ) -> int | None:
        """提交异步热切换共享源请求；与启停共享共用按频道在途防重入保护。"""
        ch_id = id(ch)
        with self._lock:
            if self._shutting_down or ch_id in self._in_flight:
                return None
            self._next_req_id += 1
            req_id = self._next_req_id
            self._in_flight[ch_id] = req_id
            self._latest_req_id[ch_id] = req_id
            self._req_meta[req_id] = (ch_id, True, "", True)

        cfg_copy = dict(share_config) if isinstance(share_config, dict) else None

        def _work() -> None:
            ok = False
            msg = ""
            try:
                res: Any = ch.switch_share_source(cfg_copy)
                if isinstance(res, tuple) and len(res) == 2:
                    ok, msg = bool(res[0]), str(res[1])
                else:
                    ok, msg = True, "已切换共享源"
            except Exception as exc:
                ok, msg = False, "切换共享源失败：%s" % exc
            self._emit_result(ch, req_id, ok, msg)

        try:
            self._pool.submit(_work)
        except RuntimeError:
            with self._lock:
                if self._in_flight.get(ch_id) == req_id:
                    self._in_flight.pop(ch_id, None)
                self._req_meta.pop(req_id, None)
            return None
        return req_id

    def _emit_result(self, ch: Channel, req_id: int, ok: bool, msg: str) -> None:
        with self._lock:
            if self._shutting_down:
                return
        try:
            self.sig_result.emit(ch, req_id, ok, msg)
        except RuntimeError:
            pass

    def consume_result_detail(self, ch_obj: object, req_id: int) -> tuple[bool, bool, str, bool]:
        """在主线程消费一次共享结果，返回 `(is_current, target_enabled, requester, switching)`。"""
        ch_id = id(ch_obj)
        with self._lock:
            meta = self._req_meta.pop(req_id, None)
            if self._in_flight.get(ch_id) == req_id:
                self._in_flight.pop(ch_id, None)
            is_current = meta is not None and self._latest_req_id.get(ch_id) == req_id
            if meta is None:
                return False, False, "", False
            return is_current, meta[1], meta[2], meta[3]

    def consume_result(self, ch_obj: object, req_id: int) -> tuple[bool, bool, str]:
        """在主线程消费一次共享结果，返回 `(is_current, target_enabled, requester)`。"""
        is_current, target_enabled, requester, _switching = self.consume_result_detail(
            ch_obj, req_id
        )
        return is_current, target_enabled, requester

    def is_in_flight(self, ch: object) -> bool:
        with self._lock:
            return id(ch) in self._in_flight

    def has_in_flight(self) -> bool:
        with self._lock:
            return bool(self._in_flight)

    def pending_target(self, ch: object) -> bool | None:
        """若指定频道存在在途共享切换，返回目标开关态，否则返回 None。"""
        with self._lock:
            req_id = self._in_flight.get(id(ch))
            if req_id is None:
                return None
            meta = self._req_meta.get(req_id)
            return meta[1] if meta is not None else None

    def pending_switching(self, ch: object) -> bool:
        """若指定频道当前在途请求为热切换共享源，返回 True。"""
        with self._lock:
            req_id = self._in_flight.get(id(ch))
            if req_id is None:
                return False
            meta = self._req_meta.get(req_id)
            return meta[3] if meta is not None else False

    def invalidate_channel(self, ch: object) -> None:
        """作废已移除频道的在途共享请求，防止滞后结果回写界面。"""
        ch_id = id(ch)
        with self._lock:
            req_id = self._in_flight.pop(ch_id, None)
            self._latest_req_id.pop(ch_id, None)
            if req_id is not None:
                self._req_meta.pop(req_id, None)

    def shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True
            self._in_flight.clear()
            self._latest_req_id.clear()
            self._req_meta.clear()


@dataclass
class _InviteEntry:
    """单条待处理共享邀请的生命周期记录（协调悬浮 Toast、控制台横幅与过期定时器）。"""

    key: tuple[object, str]
    invite_id: str
    channel: Channel
    requester: str
    timer: QTimer
    toast: ShareInviteToast | None = None
    toast_hidden: bool = False
    settled: bool = False


class ShareInviteManager(QObject):
    """统一管理共享邀请：按 (channel, requester) 去重、最多 3 条纵向堆叠、Toast 15s 自动隐藏且横幅持久可操作。"""

    MAX_VISIBLE_TOASTS = 3
    DEFAULT_TTL_MS = 15_000
    TOAST_MARGIN = 16
    TOAST_GAP = 10

    def __init__(
        self,
        panel: ViewerPanelWindow,
        *,
        on_accept: Callable[[Channel, str], None],
        on_decline: Callable[[Channel, str], None],
        ttl_ms: int = DEFAULT_TTL_MS,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._panel = panel
        self._on_accept = on_accept
        self._on_decline = on_decline
        self._ttl_ms = max(1, int(ttl_ms))
        self._seq = 0
        self._entries: dict[tuple[object, str], _InviteEntry] = {}
        # 按到达顺序维护待处理键，确保最多展示 3 条悬浮 Toast 且可按序补位与重排
        self._order: list[tuple[object, str]] = []

    def push_invite(self, ch: Channel, requester: str) -> bool:
        """登记一条共享邀请；若目标频道已在共享则静默忽略，同键重复则刷新计时器，同频道新请求替换旧项。"""
        if _channel_is_sharing(ch):
            return False

        key: tuple[object, str] = (ch, requester)
        existing = self._entries.get(key)
        if existing is not None and not existing.settled:
            # 同一队友在同一频道重复催促时仅刷新 15s Toast 倒计时（若 Toast 已自动隐藏则重新弹出），不堆叠重复卡片
            existing.toast_hidden = False
            if existing.toast is None:
                self._maybe_show_toast(existing)
                self._reflow_toasts()
            existing.timer.start(self._ttl_ms)
            return False

        need_reflow = False
        # 同一频道收到新邀请人请求时替换该频道旧邀请，防止单频道重复堆积
        same_ch_keys = [k for k in list(self._order) if k[0] is ch]
        for old_key in same_ch_keys:
            if self._remove_entry(old_key) is not None:
                need_reflow = True

        # 并发邀请上限为 MAX_VISIBLE_TOASTS，超出时淘汰最旧项以防内存与横幅堆积
        while len(self._entries) >= self.MAX_VISIBLE_TOASTS and self._order:
            if self._remove_entry(self._order[0]) is not None:
                need_reflow = True

        self._seq += 1
        invite_id = "invite:%d" % self._seq

        timer = QTimer(self)
        timer.setSingleShot(True)
        entry = _InviteEntry(
            key=key,
            invite_id=invite_id,
            channel=ch,
            requester=requester,
            timer=timer,
        )
        timer.timeout.connect(functools.partial(self._expire_entry, key))

        self._entries[key] = entry
        self._order.append(key)

        self._panel.add_share_invite(
            invite_id,
            requester,
            ch.name,
            functools.partial(self._handle_accept, key),
            functools.partial(self._handle_decline, key),
        )
        self._maybe_show_toast(entry)
        if need_reflow:
            self._reflow_toasts()
        timer.start(self._ttl_ms)
        return True

    def visible_toasts(self) -> list[ShareInviteToast]:
        """返回当前可见的悬浮邀请条列表（按从底到顶的堆叠顺序）。"""
        return [
            entry.toast
            for key in self._order
            if (entry := self._entries.get(key)) is not None and entry.toast is not None
        ]

    def pending_count(self) -> int:
        return len(self._entries)

    def dismiss_channel(self, ch: object) -> None:
        """关闭指定频道的所有待处理邀请（用于频道移除或已成功开启共享）。"""
        keys = [k for k in list(self._order) if k[0] is ch]
        for key in keys:
            self._remove_entry(key)
        if keys:
            self._promote_and_reflow()

    def clear(self) -> None:
        """清空全部待处理邀请、停止定时器并关闭所有悬浮条与横幅。"""
        for key in list(self._order):
            self._remove_entry(key)
        self._panel.clear_share_invites()

    def _maybe_show_toast(self, entry: _InviteEntry) -> None:
        visible = self.visible_toasts()
        if len(visible) >= self.MAX_VISIBLE_TOASTS:
            return
        bottom_offset = self._compute_next_bottom_offset(visible)
        toast = ShareInviteToast(
            entry.requester,
            entry.channel.name,
            functools.partial(self._handle_accept, entry.key),
            functools.partial(self._handle_decline, entry.key),
            on_closed=functools.partial(self._handle_toast_closed, entry.key),
        )
        entry.toast = toast
        # 横幅作为唯一读屏播报源，避免悬浮 Toast 与横幅同时出现时在 NVDA/Narrator 下重复朗读
        toast.show_corner(
            bottom_offset=bottom_offset,
            right_offset=self.TOAST_MARGIN,
            announce=False,
        )

    def _compute_next_bottom_offset(self, visible: list[ShareInviteToast]) -> int:
        offset = self.TOAST_MARGIN
        for toast in visible:
            toast.adjustSize()
            h = max(toast.height(), toast.sizeHint().height())
            offset += h + self.TOAST_GAP
        return offset

    def _reflow_toasts(self) -> None:
        offset = self.TOAST_MARGIN
        for toast in self.visible_toasts():
            toast.move_to_corner(bottom_offset=offset, right_offset=self.TOAST_MARGIN)
            h = max(toast.height(), toast.sizeHint().height())
            offset += h + self.TOAST_GAP

    def _promote_and_reflow(self) -> None:
        visible_count = len(self.visible_toasts())
        if visible_count < self.MAX_VISIBLE_TOASTS:
            for key in self._order:
                entry = self._entries.get(key)
                if (
                    entry is not None
                    and not entry.settled
                    and not entry.toast_hidden
                    and entry.toast is None
                ):
                    self._maybe_show_toast(entry)
                    visible_count += 1
                    if visible_count >= self.MAX_VISIBLE_TOASTS:
                        break
        self._reflow_toasts()

    def _remove_entry(self, key: tuple[object, str]) -> _InviteEntry | None:
        entry = self._entries.pop(key, None)
        if key in self._order:
            self._order.remove(key)
        if entry is None:
            return None
        entry.settled = True
        entry.timer.stop()
        entry.timer.deleteLater()
        self._panel.dismiss_share_invite(entry.invite_id)
        if entry.toast is not None:
            toast = entry.toast
            entry.toast = None
            try:
                toast.close_silently()
                toast.deleteLater()
            except RuntimeError:
                pass
        return entry

    def _handle_toast_closed(self, key: tuple[object, str]) -> None:
        entry = self._remove_entry(key)
        if entry is None:
            return
        self._promote_and_reflow()

    def _handle_accept(self, key: tuple[object, str]) -> None:
        entry = self._remove_entry(key)
        if entry is None:
            return
        self._promote_and_reflow()
        self._on_accept(entry.channel, entry.requester)

    def _handle_decline(self, key: tuple[object, str]) -> None:
        entry = self._remove_entry(key)
        if entry is None:
            return
        self._promote_and_reflow()
        self._on_decline(entry.channel, entry.requester)

    def _expire_entry(self, key: tuple[object, str]) -> None:
        """15s 定时器到期时仅隐藏悬浮 Toast，保留控制台横幅中的待处理邀请供键盘与读屏用户随时处理。"""
        entry = self._entries.get(key)
        if entry is None or entry.settled:
            return
        entry.timer.stop()
        entry.toast_hidden = True
        toast = entry.toast
        entry.toast = None
        if toast is not None:
            try:
                toast.close_silently()
                toast.deleteLater()
            except RuntimeError:
                pass
        self._reflow_toasts()
