# -*- coding: utf-8 -*-
"""统一共享前选择器对话框：应用窗口 / 整个屏幕选项卡、实时缩略图、刷新与画质预设。"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QCloseEvent, QColor, QIcon, QImage, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from cooppeek.media.capture import FrameBGR, MonitorRect, list_monitor_rects
from cooppeek.media.windows import (
    WindowInfo,
    capture_monitor_thumbnail,
    capture_window_thumbnail,
    list_capturable_windows,
)
from cooppeek.ui import tokens as T
from cooppeek.ui.widgets import (
    ValidationBanner,
    bind_accessible_label,
    get_announcer,
    plain_label,
    plain_tooltip,
)

SHARE_RESOLUTION_PRESETS: tuple[tuple[str, int], ...] = (
    ("480p (854×480)", 854),
    ("720p (1280×720)", 1280),
    ("1080p (1920×1080)", 1920),
    ("原始分辨率", 0),
)

SHARE_FPS_PRESETS: tuple[tuple[str, int], ...] = (
    ("15 FPS", 15),
    ("30 FPS", 30),
    ("60 FPS", 60),
)

_THUMB_W = 192
_THUMB_H = 108


@dataclass(frozen=True, slots=True)
class ShareSelection:
    """用户在共享选择器中确认的共享源与画质参数。"""

    source_type: Literal["window", "monitor"]
    monitor: int = 1
    window_hwnd: int | None = None
    window_title: str = ""
    process_name: str = ""
    backend: str = "mss"
    target_width: int = 1280
    fps: int = 30

    def to_config_dict(self) -> dict[str, Any]:
        """转换为可持久化到 viewer.share 的字典结构。"""
        return {
            "source_type": self.source_type,
            "monitor": int(self.monitor),
            "window_hwnd": int(self.window_hwnd) if self.window_hwnd else 0,
            "window_title": self.window_title,
            "process_name": self.process_name,
            "backend": self.backend,
            "fps": int(self.fps),
            "target_width": int(self.target_width),
        }

    def display_label(self) -> str:
        """生成用于状态栏与摘要的可读共享源名称。"""
        if self.source_type == "window" and self.window_title:
            if self.process_name:
                return "%s (%s)" % (self.window_title, self.process_name)
            return self.window_title
        if self.monitor == 0:
            return "全部屏幕"
        return "显示器 %d" % self.monitor


def bgr_to_qpixmap(
    bgr: FrameBGR | None,
    *,
    width: int = _THUMB_W,
    height: int = _THUMB_H,
    placeholder: str = "无预览",
) -> QPixmap:
    """安全将 BGR numpy 数组拷贝为 QPixmap（严格按 bytesPerLine 4 字节对齐），失败时绘制暗色占位图。"""
    if bgr is not None and bgr.ndim == 3 and bgr.shape[0] > 0 and bgr.shape[1] > 0:
        h, w = int(bgr.shape[0]), int(bgr.shape[1])
        img = QImage(w, h, QImage.Format.Format_BGR888)
        bpl = img.bytesPerLine()
        buf = memoryview(img.bits()).cast("B")
        row_bytes = w * 3
        src = np.ascontiguousarray(bgr, dtype=np.uint8)
        if bpl == row_bytes:
            buf[: h * row_bytes] = src.tobytes()
        else:
            for row in range(h):
                start = row * bpl
                buf[start : start + row_bytes] = src[row].tobytes()
        pix = QPixmap.fromImage(img)
        if not pix.isNull():
            scaled = pix.scaled(
                width,
                height,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            canvas = QPixmap(width, height)
            canvas.fill(QColor(T.BG_DEEP))
            painter = QPainter(canvas)
            painter.drawPixmap(
                (width - scaled.width()) // 2,
                (height - scaled.height()) // 2,
                scaled,
            )
            painter.end()
            return canvas

    canvas = QPixmap(width, height)
    canvas.fill(QColor(T.BG_DEEP))
    painter = QPainter(canvas)
    painter.setPen(QColor(T.BORDER_SUBTLE))
    painter.drawRect(0, 0, width - 1, height - 1)
    painter.setPen(QColor(T.FG_TERTIARY))
    painter.drawText(canvas.rect(), Qt.AlignmentFlag.AlignCenter, placeholder)
    painter.end()
    return canvas


def _make_loading_pixmap(
    *,
    width: int = _THUMB_W,
    height: int = _THUMB_H,
    label: str = "加载预览…",
) -> QPixmap:
    """绘制暗色加载占位骨架缩略图（必须在 Qt 主线程调用）。"""
    canvas = QPixmap(width, height)
    canvas.fill(QColor(T.BG_DEEP))
    painter = QPainter(canvas)
    grad = QLinearGradient(0.0, 0.0, float(width), 0.0)
    grad.setColorAt(0.0, QColor(T.BG_SIDEBAR))
    grad.setColorAt(0.5, QColor(T.BG_RAISED))
    grad.setColorAt(1.0, QColor(T.BG_SIDEBAR))
    painter.fillRect(1, 1, max(0, width - 2), max(0, height - 2), grad)
    painter.setPen(QColor(T.BORDER_SUBTLE))
    painter.drawRect(0, 0, width - 1, height - 1)
    painter.setPen(QColor(T.FG_TERTIARY))
    painter.drawText(canvas.rect(), Qt.AlignmentFlag.AlignCenter, label)
    painter.end()
    return canvas


def _truncate_text(text: str, max_chars: int = 24) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1] + "…"


class SharePickerDialog(QDialog):
    """统一预共享选择器：后台异步枚举与缩略图采集、选项卡保活、画质预设与窗口提示。"""

    _sig_sources_ready = Signal(int, object, object, str, str, bool)
    _sig_thumb_ready = Signal(int, str, int, object)
    _sig_refresh_done = Signal(int)

    def __init__(
        self,
        *,
        initial_settings: dict[str, Any] | None = None,
        title_suffix: str = "",
        windows_provider: Callable[[], list[WindowInfo]] | None = None,
        monitors_provider: Callable[[], list[MonitorRect]] | None = None,
        window_thumb_provider: Callable[[WindowInfo], FrameBGR | None] | None = None,
        monitor_thumb_provider: Callable[[MonitorRect], FrameBGR | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(("选择共享源 · %s" % title_suffix) if title_suffix else "选择共享源")
        self.setMinimumSize(680, 520)
        self.resize(740, 560)

        self._initial = dict(initial_settings) if isinstance(initial_settings, dict) else {}
        self._windows_provider = (
            windows_provider if windows_provider is not None else list_capturable_windows
        )
        self._monitors_provider = (
            monitors_provider if monitors_provider is not None else list_monitor_rects
        )
        self._window_thumb_provider = (
            window_thumb_provider
            if window_thumb_provider is not None
            else (
                lambda w: capture_window_thumbnail(w.hwnd, w.rect, max_w=_THUMB_W, max_h=_THUMB_H)
            )
        )
        self._monitor_thumb_provider = (
            monitor_thumb_provider
            if monitor_thumb_provider is not None
            else (lambda r: capture_monitor_thumbnail(r, max_w=_THUMB_W, max_h=_THUMB_H))
        )

        self._windows: list[WindowInfo] = []
        self._monitors: list[MonitorRect] = []
        self._win_items_by_hwnd: dict[int, QListWidgetItem] = {}
        self._scr_items_by_idx: dict[int, QListWidgetItem] = {}
        self._refresh_gen: int = 0
        self._cancel_event: threading.Event | None = None
        self._refresh_loading: bool = False
        self._closed: bool = False
        self._initial_tab_applied: bool = False
        self._user_switched_tab: bool = False
        self._programmatic_tab_change: bool = False
        self.result_selection: ShareSelection | None = None

        self._sig_sources_ready.connect(self._on_sources_ready, Qt.ConnectionType.QueuedConnection)
        self._sig_thumb_ready.connect(self._on_thumb_ready, Qt.ConnectionType.QueuedConnection)
        self._sig_refresh_done.connect(self._on_refresh_done, Qt.ConnectionType.QueuedConnection)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        # 顶部标题与刷新按钮
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(10)
        hdr_col = QVBoxLayout()
        hdr_col.setSpacing(2)
        hdr_col.addWidget(plain_label("选择要共享的窗口或屏幕", self, role="title"))
        hdr_col.addWidget(
            plain_label(
                "仅在你点击「开始共享」后才会开始采集并上传画面，可随时停止或更换源。",
                self,
                role="muted",
                word_wrap=True,
            )
        )
        hdr_row.addLayout(hdr_col, 1)

        self._refresh_btn = QPushButton("刷新列表", self)
        self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_btn.setToolTip("重新扫描当前打开的应用窗口与显示器")
        self._refresh_btn.clicked.connect(
            lambda _checked=False: self.refresh_sources(initial=False)
        )
        hdr_row.addWidget(self._refresh_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(hdr_row)

        self._err = ValidationBanner(self)
        lay.addWidget(self._err)

        # 选项卡：应用窗口 / 整个屏幕
        self._tabs = QTabWidget(self)

        win_tab = QWidget(self)
        win_tab.setProperty("role", "tab-body")
        win_lay = QVBoxLayout(win_tab)
        win_lay.setContentsMargins(12, 12, 12, 12)
        win_lay.setSpacing(8)

        # 最小化窗口与遮挡提示条
        notice_bar = QFrame(win_tab)
        notice_bar.setProperty("role", "info-bar")
        notice_bar.setStyleSheet(
            f'QFrame[role="info-bar"] {{ background-color: {T.BG_SIDEBAR}; '
            f"border: 1px solid {T.BORDER_SUBTLE}; border-radius: {T.RADIUS_SM}px; }}"
        )
        notice_lay = QHBoxLayout(notice_bar)
        notice_lay.setContentsMargins(10, 7, 10, 7)
        notice_lay.setSpacing(6)
        notice_icon = plain_label("ⓘ", notice_bar, role="muted")
        notice_lay.addWidget(notice_icon, 0, Qt.AlignmentFlag.AlignTop)
        self._win_notice_lbl = plain_label(
            "最小化的窗口需先还原才会显示；重叠在目标窗口上方的其他窗口也会被采集",
            notice_bar,
            role="muted",
            word_wrap=True,
        )
        notice_lay.addWidget(self._win_notice_lbl, 1)
        win_lay.addWidget(notice_bar)

        self._win_list = self._make_card_list(win_tab)
        self._win_list.currentRowChanged.connect(self._on_selection_changed)
        self._win_list.itemDoubleClicked.connect(lambda _item: self._on_confirm())
        win_lay.addWidget(
            bind_accessible_label(
                "可共享的应用窗口",
                self._win_list,
                description="选择要追踪采集的单个游戏或应用窗口",
                parent=win_tab,
            )
        )
        win_lay.addWidget(self._win_list, 1)
        self._win_empty_lbl = plain_label(
            "未检测到可采集的应用窗口。若目标窗口已最小化，请先还原后再点击「刷新列表」，也可切换到「整个屏幕」。",
            win_tab,
            role="muted",
            word_wrap=True,
        )
        self._win_empty_lbl.setVisible(False)
        win_lay.addWidget(self._win_empty_lbl)
        self._tabs.addTab(win_tab, "应用窗口")

        scr_tab = QWidget(self)
        scr_tab.setProperty("role", "tab-body")
        scr_lay = QVBoxLayout(scr_tab)
        scr_lay.setContentsMargins(12, 12, 12, 12)
        scr_lay.setSpacing(8)
        self._scr_list = self._make_card_list(scr_tab)
        self._scr_list.currentRowChanged.connect(self._on_selection_changed)
        self._scr_list.itemDoubleClicked.connect(lambda _item: self._on_confirm())
        scr_lay.addWidget(
            bind_accessible_label(
                "可共享的屏幕",
                self._scr_list,
                description="选择要共享的整个显示器或全部虚拟桌面",
                parent=scr_tab,
            )
        )
        scr_lay.addWidget(self._scr_list, 1)
        self._scr_empty_lbl = plain_label(
            "未检测到可用显示器，请点击右上角「刷新列表」或错误提示中的「重试」重新扫描。",
            scr_tab,
            role="muted",
            word_wrap=True,
        )
        self._scr_empty_lbl.setVisible(False)
        scr_lay.addWidget(self._scr_empty_lbl)
        self._tabs.addTab(scr_tab, "整个屏幕")

        pref_type = str(self._initial.get("source_type", "window") or "window").lower()
        self._set_tab_programmatically(1 if pref_type == "monitor" else 0)
        self._tabs.currentChanged.connect(self._on_tab_changed)
        lay.addWidget(self._tabs, 1)

        # 画质与帧率预设栏
        qual_bar = QFrame(self)
        qual_bar.setProperty("role", "card")
        qb_lay = QHBoxLayout(qual_bar)
        qb_lay.setContentsMargins(12, 10, 12, 10)
        qb_lay.setSpacing(12)

        self._res_combo = QComboBox(qual_bar)
        for label, width_val in SHARE_RESOLUTION_PRESETS:
            self._res_combo.addItem(label, width_val)
        qb_lay.addWidget(
            bind_accessible_label(
                "清晰度",
                self._res_combo,
                description="选择上传画面的最大分辨率预设",
                parent=qual_bar,
            )
        )
        qb_lay.addWidget(self._res_combo)

        self._fps_combo = QComboBox(qual_bar)
        for label, fps_val in SHARE_FPS_PRESETS:
            self._fps_combo.addItem(label, fps_val)
        qb_lay.addWidget(
            bind_accessible_label(
                "帧率",
                self._fps_combo,
                description="选择上传画面的目标帧率预设",
                parent=qual_bar,
            )
        )
        qb_lay.addWidget(self._fps_combo)

        qb_lay.addStretch(1)
        self._summary_lbl = plain_label("", qual_bar, role="mono")
        qb_lay.addWidget(self._summary_lbl)
        lay.addWidget(qual_bar)

        # 底部操作按钮
        btns = QHBoxLayout()
        btns.setSpacing(8)
        btns.addStretch(1)
        self._cancel_btn = QPushButton("取消", self)
        self._cancel_btn.clicked.connect(self.reject)
        self._start_btn = QPushButton("开始共享", self)
        self._start_btn.setProperty("variant", "primary")
        self._start_btn.setDefault(True)
        self._start_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._start_btn.clicked.connect(self._on_confirm)
        btns.addWidget(self._cancel_btn)
        btns.addWidget(self._start_btn)
        lay.addLayout(btns)

        self._apply_initial_quality()
        self.refresh_sources(initial=True)

    @staticmethod
    def _make_card_list(parent: QWidget) -> QListWidget:
        lw = QListWidget(parent)
        lw.setViewMode(QListView.ViewMode.IconMode)
        lw.setResizeMode(QListView.ResizeMode.Adjust)
        lw.setMovement(QListView.Movement.Static)
        lw.setWrapping(True)
        lw.setWordWrap(True)
        lw.setSpacing(10)
        lw.setIconSize(QSize(_THUMB_W, _THUMB_H))
        lw.setGridSize(QSize(_THUMB_W + 28, _THUMB_H + 62))
        lw.setUniformItemSizes(False)
        lw.setMinimumHeight(180)
        return lw

    def _apply_initial_quality(self) -> None:
        init_w = int(self._initial.get("target_width", 1280) or 0)
        ridx = self._res_combo.findData(init_w)
        if ridx < 0:
            ridx = self._res_combo.findData(1280)
        if ridx >= 0:
            self._res_combo.setCurrentIndex(ridx)

        init_fps = int(self._initial.get("fps", 30) or 30)
        fidx = self._fps_combo.findData(init_fps)
        if fidx < 0:
            fidx = self._fps_combo.findData(30)
        if fidx >= 0:
            self._fps_combo.setCurrentIndex(fidx)

    def _set_tab_programmatically(self, idx: int) -> None:
        self._programmatic_tab_change = True
        try:
            self._tabs.setCurrentIndex(idx)
        finally:
            self._programmatic_tab_change = False

    def _on_tab_changed(self, _index: int) -> None:
        if not self._programmatic_tab_change:
            self._user_switched_tab = True
        self._on_selection_changed()

    def _set_refresh_loading(self, loading: bool) -> None:
        self._refresh_loading = bool(loading)
        if self._refresh_loading:
            self._refresh_btn.setText("刷新中…")
            self._refresh_btn.setProperty("loading", "true")
            self._refresh_btn.setToolTip("正在后台扫描与加载预览，点击可重新扫描")
        else:
            self._refresh_btn.setText("刷新列表")
            self._refresh_btn.setProperty("loading", "false")
            self._refresh_btn.setToolTip("重新扫描当前打开的应用窗口与显示器")

    @staticmethod
    def _safe_emit(signal: Any, *args: Any) -> None:
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _cancel_active_refresh(self) -> None:
        self._refresh_gen += 1
        prev = self._cancel_event
        if prev is not None:
            prev.set()
        self._cancel_event = None

    def done(self, r: int) -> None:
        self._closed = True
        self._cancel_active_refresh()
        super().done(r)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closed = True
        self._cancel_active_refresh()
        super().closeEvent(event)

    @staticmethod
    def _ordered_monitor_indices(rects: list[MonitorRect]) -> list[int]:
        if not rects:
            return []
        if len(rects) == 1:
            return [0]
        ordered = list(range(1, len(rects)))
        ordered.append(0)
        return ordered

    def refresh_sources(self, *, initial: bool = False) -> None:
        """在后台线程重新扫描可见应用窗口与显示器，并异步增量回填缩略图。"""
        if self._closed:
            return
        self._cancel_active_refresh()
        gen = self._refresh_gen
        is_initial = bool(initial)
        cancel_evt = threading.Event()
        self._cancel_event = cancel_evt

        self._err.clear_message()
        self._set_refresh_loading(True)
        self._on_selection_changed()

        active_tab = self._tabs.currentIndex()
        win_provider = self._windows_provider
        mon_provider = self._monitors_provider
        win_thumb_provider = self._window_thumb_provider
        mon_thumb_provider = self._monitor_thumb_provider

        def _worker() -> None:
            try:
                if cancel_evt.is_set():
                    return
                win_err = ""
                mon_err = ""
                try:
                    windows = list(win_provider())
                except Exception as exc:
                    windows = []
                    win_err = str(exc).strip() or type(exc).__name__
                if cancel_evt.is_set():
                    return
                try:
                    monitors = list(mon_provider())
                except Exception as exc:
                    monitors = []
                    mon_err = str(exc).strip() or type(exc).__name__
                if cancel_evt.is_set():
                    return

                self._safe_emit(
                    self._sig_sources_ready,
                    gen,
                    windows,
                    monitors,
                    win_err,
                    mon_err,
                    is_initial,
                )

                def _capture_windows() -> None:
                    for win in windows:
                        if cancel_evt.is_set():
                            return
                        try:
                            thumb = win_thumb_provider(win)
                        except Exception:
                            thumb = None
                        if cancel_evt.is_set():
                            return
                        self._safe_emit(self._sig_thumb_ready, gen, "window", int(win.hwnd), thumb)

                def _capture_monitors() -> None:
                    for mon_idx in self._ordered_monitor_indices(monitors):
                        if cancel_evt.is_set():
                            return
                        rect = monitors[mon_idx]
                        try:
                            thumb = mon_thumb_provider(rect)
                        except Exception:
                            thumb = None
                        if cancel_evt.is_set():
                            return
                        self._safe_emit(self._sig_thumb_ready, gen, "monitor", int(mon_idx), thumb)

                if active_tab == 1:
                    _capture_monitors()
                    _capture_windows()
                else:
                    _capture_windows()
                    _capture_monitors()
            finally:
                self._safe_emit(self._sig_refresh_done, gen)

        th = threading.Thread(target=_worker, name="share-picker-thumb-%d" % gen, daemon=True)
        th.start()

    def _on_sources_ready(
        self,
        gen: int,
        windows_obj: object,
        monitors_obj: object,
        win_err: str,
        mon_err: str,
        initial: bool,
    ) -> None:
        if self._closed or gen != self._refresh_gen:
            return
        self._windows = list(windows_obj) if isinstance(windows_obj, list) else []
        self._monitors = list(monitors_obj) if isinstance(monitors_obj, list) else []

        self._populate_windows()
        self._populate_monitors()

        # 仅首次打开（initial=True）按 initial_settings["source_type"] 选择初始选项卡；手动刷新保留当前选项卡
        if initial and not self._initial_tab_applied:
            self._initial_tab_applied = True
            if not self._user_switched_tab:
                pref_type = str(self._initial.get("source_type", "window") or "window").lower()
                if pref_type == "monitor" or (not self._windows and self._monitors):
                    self._set_tab_programmatically(1)
                else:
                    self._set_tab_programmatically(0)

        err_parts: list[str] = []
        if win_err:
            err_parts.append("扫描应用窗口失败：%s" % win_err)
        if mon_err:
            err_parts.append("扫描显示器失败：%s" % mon_err)
        if err_parts:
            self._err.show_error(
                "；".join(err_parts),
                focus_target=False,
                action_text="重试",
                on_action=self.refresh_sources,
            )
        else:
            self._err.clear_message()

        self._on_selection_changed()

        # 仅在手动刷新完成且无错误横幅抢占时温和播报最新计数与空窗口引导（WCAG 2.2 SC 4.1.3）
        if not initial and not err_parts:
            win_count = len(self._windows)
            mon_count = self._scr_list.count()
            if win_count > 0:
                status_msg = "列表已刷新：共 %d 个可共享窗口、%d 个屏幕" % (win_count, mon_count)
            else:
                status_msg = "列表已刷新：共 0 个可共享窗口、%d 个屏幕。%s" % (
                    mon_count,
                    self._win_empty_lbl.text(),
                )
            get_announcer().announce(self, status_msg, urgency="polite", force=True)

    def _on_thumb_ready(self, gen: int, kind: str, key: int, thumb_obj: object) -> None:
        if self._closed or gen != self._refresh_gen:
            return
        thumb: FrameBGR | None = thumb_obj if isinstance(thumb_obj, np.ndarray) else None
        if kind == "window":
            item = self._win_items_by_hwnd.get(key)
            if item is None:
                return
            win = item.data(Qt.ItemDataRole.UserRole)
            placeholder = (
                win.process_name if isinstance(win, WindowInfo) and win.process_name else "窗口预览"
            )
            pix = bgr_to_qpixmap(thumb, placeholder=placeholder)
            item.setIcon(QIcon(pix))
        elif kind == "monitor":
            item = self._scr_items_by_idx.get(key)
            if item is None:
                return
            name = "全部屏幕" if key == 0 else ("显示器 %d" % key)
            pix = bgr_to_qpixmap(thumb, placeholder=name)
            item.setIcon(QIcon(pix))

    def _on_refresh_done(self, gen: int) -> None:
        if self._closed or gen != self._refresh_gen:
            return
        self._set_refresh_loading(False)

    def _populate_windows(self) -> None:
        prev_hwnd = 0
        cur_item = self._win_list.currentItem()
        if cur_item is not None:
            cur_win = cur_item.data(Qt.ItemDataRole.UserRole)
            if isinstance(cur_win, WindowInfo):
                prev_hwnd = cur_win.hwnd

        self._win_list.clear()
        self._win_items_by_hwnd.clear()
        target_hwnd = prev_hwnd or int(self._initial.get("window_hwnd", 0) or 0)
        selected_row = 0
        loading_icon = QIcon(_make_loading_pixmap())
        for idx, win in enumerate(self._windows):
            w = int(win.rect["width"])
            h = int(win.rect["height"])
            sub = win.process_name or ("%dx%d" % (w, h))
            text = "%s\n%s · %dx%d" % (
                _truncate_text(win.title, 22),
                _truncate_text(sub, 16),
                w,
                h,
            )
            item = QListWidgetItem(loading_icon, text)
            item.setSizeHint(QSize(_THUMB_W + 20, _THUMB_H + 54))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            item.setData(Qt.ItemDataRole.UserRole, win)
            a11y_name = "%s (%s)" % (win.title, win.process_name) if win.process_name else win.title
            a11y_desc = "进程：%s，尺寸：%dx%d" % (win.process_name or "未知", w, h)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, a11y_name)
            item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, a11y_desc)
            item.setToolTip(
                plain_tooltip(
                    "%s\n进程：%s\n尺寸：%dx%d" % (win.title, win.process_name or "未知", w, h)
                )
            )
            self._win_list.addItem(item)
            self._win_items_by_hwnd[int(win.hwnd)] = item
            if target_hwnd and win.hwnd == target_hwnd:
                selected_row = idx

        has_windows = len(self._windows) > 0
        self._win_empty_lbl.setVisible(not has_windows)
        if has_windows:
            self._win_list.setCurrentRow(selected_row)

    def _populate_monitors(self) -> None:
        prev_mon: int | None = None
        cur_item = self._scr_list.currentItem()
        if cur_item is not None:
            cur_mon = cur_item.data(Qt.ItemDataRole.UserRole)
            if isinstance(cur_mon, int):
                prev_mon = cur_mon

        self._scr_list.clear()
        self._scr_items_by_idx.clear()
        rects = self._monitors
        ordered_indices = self._ordered_monitor_indices(rects)

        saved_mon = prev_mon if prev_mon is not None else int(self._initial.get("monitor", 1) or 1)
        selected_row = 0
        loading_icon = QIcon(_make_loading_pixmap())
        for row_idx, mon_idx in enumerate(ordered_indices):
            rect = rects[mon_idx]
            name = "全部屏幕" if mon_idx == 0 else ("显示器 %d" % mon_idx)
            w = int(rect.get("width", 0))
            h = int(rect.get("height", 0))
            left = int(rect.get("left", 0))
            top = int(rect.get("top", 0))
            item = QListWidgetItem(loading_icon, "%s\n%dx%d" % (name, w, h))
            item.setSizeHint(QSize(_THUMB_W + 20, _THUMB_H + 54))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            item.setData(Qt.ItemDataRole.UserRole, mon_idx)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, "%s，%dx%d" % (name, w, h))
            item.setData(
                Qt.ItemDataRole.AccessibleDescriptionRole,
                "尺寸：%dx%d，位置：(%d, %d)" % (w, h, left, top),
            )
            item.setToolTip(plain_tooltip("%s (%dx%d @%d,%d)" % (name, w, h, left, top)))
            self._scr_list.addItem(item)
            self._scr_items_by_idx[int(mon_idx)] = item
            if mon_idx == saved_mon:
                selected_row = row_idx

        has_monitors = self._scr_list.count() > 0
        self._scr_empty_lbl.setVisible(not has_monitors)
        if has_monitors:
            self._scr_list.setCurrentRow(selected_row)

    def current_selection(self) -> ShareSelection | None:
        """返回当前选项卡中选中的共享源及画质参数；未选中时返回 None。"""
        target_w = int(self._res_combo.currentData() or 0)
        fps = int(self._fps_combo.currentData() or 30)
        backend = str(self._initial.get("backend", "mss") or "mss")

        if self._tabs.currentIndex() == 0:
            item = self._win_list.currentItem()
            if item is None:
                return None
            win = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(win, WindowInfo):
                return None
            return ShareSelection(
                source_type="window",
                monitor=1,
                window_hwnd=win.hwnd,
                window_title=win.title,
                process_name=win.process_name,
                backend=backend,
                target_width=target_w,
                fps=fps,
            )

        item = self._scr_list.currentItem()
        if item is None:
            return None
        mon_idx = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(mon_idx, int):
            return None
        return ShareSelection(
            source_type="monitor",
            monitor=mon_idx,
            window_hwnd=None,
            window_title="",
            process_name="",
            backend=backend,
            target_width=target_w,
            fps=fps,
        )

    def _on_selection_changed(self) -> None:
        if not hasattr(self, "_res_combo") or not hasattr(self, "_summary_lbl"):
            return
        sel = self.current_selection()
        if hasattr(self, "_start_btn"):
            self._start_btn.setEnabled(sel is not None)
        if sel is None:
            compact_text = "未选择共享源"
            full_text = compact_text
        else:
            full_label = sel.display_label()
            compact_text = "已选：%s" % _truncate_text(full_label, 26)
            full_text = "已选：%s" % full_label
        self._summary_lbl.setText(compact_text)
        self._summary_lbl.setToolTip(plain_tooltip(full_text))
        if self._summary_lbl.accessibleName() != full_text:
            self._summary_lbl.setAccessibleName(full_text)
            get_announcer().notify_name_changed(self._summary_lbl)

    def _on_confirm(self) -> None:
        sel = self.current_selection()
        if sel is None:
            target = self._win_list if self._tabs.currentIndex() == 0 else self._scr_list
            self._err.show_error("请先选择一个要共享的应用窗口或屏幕", target=target)
            return
        self._err.clear_message()
        self.result_selection = sel
        self.accept()
