# -*- coding: utf-8 -*-
"""统一共享前选择器对话框：应用窗口 / 整个屏幕选项卡、实时缩略图、刷新与画质预设。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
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


def _truncate_text(text: str, max_chars: int = 24) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1] + "…"


class SharePickerDialog(QDialog):
    """统一预共享选择器：支持选择单个应用窗口或整个屏幕，并预设清晰度与帧率。"""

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
        self.result_selection: ShareSelection | None = None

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
        self._refresh_btn.clicked.connect(self.refresh_sources)
        hdr_row.addWidget(self._refresh_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(hdr_row)

        self._err = ValidationBanner(self)
        lay.addWidget(self._err)

        # 选项卡：应用窗口 / 整个屏幕
        self._tabs = QTabWidget(self)
        self._tabs.currentChanged.connect(self._on_selection_changed)

        win_tab = QWidget(self)
        win_tab.setProperty("role", "tab-body")
        win_lay = QVBoxLayout(win_tab)
        win_lay.setContentsMargins(12, 12, 12, 12)
        win_lay.setSpacing(8)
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
            "未检测到可采集的应用窗口，请先打开目标游戏或点击右上角「刷新列表」，也可切换到「整个屏幕」。",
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
        self._tabs.addTab(scr_tab, "整个屏幕")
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
        self.refresh_sources()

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
        lw.setMinimumHeight(230)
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

    def refresh_sources(self) -> None:
        """重新扫描当前可见应用窗口与显示器并刷新缩略图卡片。"""
        self._err.clear_message()
        try:
            self._windows = list(self._windows_provider())
        except Exception:
            self._windows = []
        try:
            self._monitors = list(self._monitors_provider())
        except Exception:
            self._monitors = []

        self._populate_windows()
        self._populate_monitors()

        # 按上次偏好或默认策略选中初始选项卡
        pref_type = str(self._initial.get("source_type", "window") or "window").lower()
        if pref_type == "monitor" or not self._windows:
            self._tabs.setCurrentIndex(1)
        else:
            self._tabs.setCurrentIndex(0)
        self._on_selection_changed()

    def _populate_windows(self) -> None:
        self._win_list.clear()
        saved_hwnd = int(self._initial.get("window_hwnd", 0) or 0)
        selected_row = 0
        for idx, win in enumerate(self._windows):
            try:
                thumb = self._window_thumb_provider(win)
            except Exception:
                thumb = None
            pix = bgr_to_qpixmap(thumb, placeholder=win.process_name or "窗口预览")
            sub = win.process_name or ("%dx%d" % (win.rect["width"], win.rect["height"]))
            text = "%s\n%s · %dx%d" % (
                _truncate_text(win.title, 22),
                _truncate_text(sub, 16),
                int(win.rect["width"]),
                int(win.rect["height"]),
            )
            item = QListWidgetItem(QIcon(pix), text)
            item.setSizeHint(QSize(_THUMB_W + 20, _THUMB_H + 54))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            item.setData(Qt.ItemDataRole.UserRole, win)
            item.setToolTip(
                plain_tooltip(
                    "%s\n进程：%s\n尺寸：%dx%d"
                    % (win.title, win.process_name or "未知", win.rect["width"], win.rect["height"])
                )
            )
            self._win_list.addItem(item)
            if saved_hwnd and win.hwnd == saved_hwnd:
                selected_row = idx

        has_windows = len(self._windows) > 0
        self._win_empty_lbl.setVisible(not has_windows)
        if has_windows:
            self._win_list.setCurrentRow(selected_row)

    def _populate_monitors(self) -> None:
        self._scr_list.clear()
        rects = self._monitors
        if not rects:
            rects = [
                {"left": 0, "top": 0, "width": 1920, "height": 1080},
                {"left": 0, "top": 0, "width": 1920, "height": 1080},
            ]
        # 优先列出各独立显示器（1..N），末尾保留全部屏幕（0）
        ordered_indices: list[int] = list(range(1, len(rects)))
        if len(rects) > 1:
            ordered_indices.append(0)
        elif len(rects) == 1:
            ordered_indices = [0]

        saved_mon = int(self._initial.get("monitor", 1) or 1)
        selected_row = 0
        for row_idx, mon_idx in enumerate(ordered_indices):
            rect = rects[mon_idx]
            try:
                thumb = self._monitor_thumb_provider(rect)
            except Exception:
                thumb = None
            name = "全部屏幕" if mon_idx == 0 else ("显示器 %d" % mon_idx)
            pix = bgr_to_qpixmap(thumb, placeholder=name)
            w = int(rect.get("width", 0))
            h = int(rect.get("height", 0))
            left = int(rect.get("left", 0))
            top = int(rect.get("top", 0))
            item = QListWidgetItem(QIcon(pix), "%s\n%dx%d" % (name, w, h))
            item.setSizeHint(QSize(_THUMB_W + 20, _THUMB_H + 54))
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            item.setData(Qt.ItemDataRole.UserRole, mon_idx)
            item.setToolTip(plain_tooltip("%s (%dx%d @%d,%d)" % (name, w, h, left, top)))
            self._scr_list.addItem(item)
            if mon_idx == saved_mon:
                selected_row = row_idx

        if self._scr_list.count() > 0:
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
        if sel is None:
            self._summary_lbl.setText("未选择共享源")
        else:
            self._summary_lbl.setText("已选：%s" % _truncate_text(sel.display_label(), 26))

    def _on_confirm(self) -> None:
        sel = self.current_selection()
        if sel is None:
            target = self._win_list if self._tabs.currentIndex() == 0 else self._scr_list
            self._err.show_error("请先选择一个要共享的应用窗口或屏幕", target=target)
            return
        self._err.clear_message()
        self.result_selection = sel
        self.accept()
