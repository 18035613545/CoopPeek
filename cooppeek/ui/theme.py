# -*- coding: utf-8 -*-
"""全局 QSS 主题拼装与字体回退链（全部色值来自 tokens.py）。"""

from __future__ import annotations

import gc

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QProxyStyle,
    QStyle,
    QStyleFactory,
    QStyleOption,
    QStyleOptionComplex,
    QStyleOptionSlider,
    QStyleOptionSpinBox,
    QWidget,
)

from cooppeek.ui import dpi
from cooppeek.ui import tokens as T

_SCROLLBAR_THUMB_THICKNESS = 8
_SCROLLBAR_THUMB_MARGIN = 2


def build_palette() -> QPalette:
    """从设计令牌构造全暗色 QPalette（覆盖 Active / Inactive / Disabled 组）。"""
    pal = QPalette()

    active_roles: tuple[tuple[QPalette.ColorRole, str], ...] = (
        (QPalette.ColorRole.Window, T.BG_BASE),
        (QPalette.ColorRole.WindowText, T.FG_PRIMARY),
        (QPalette.ColorRole.Base, T.BG_INPUT),
        (QPalette.ColorRole.AlternateBase, T.BG_RAISED),
        (QPalette.ColorRole.ToolTipBase, T.BG_DEEP),
        (QPalette.ColorRole.ToolTipText, T.FG_PRIMARY),
        (QPalette.ColorRole.Text, T.FG_PRIMARY),
        (QPalette.ColorRole.PlaceholderText, T.FG_TERTIARY),
        (QPalette.ColorRole.Button, T.BG_HOVER),
        (QPalette.ColorRole.ButtonText, T.FG_PRIMARY),
        (QPalette.ColorRole.BrightText, T.FG_ON_ACCENT),
        (QPalette.ColorRole.Link, T.ACCENT_TEXT),
        (QPalette.ColorRole.LinkVisited, T.ACCENT_TEXT),
        (QPalette.ColorRole.Highlight, T.ACCENT),
        (QPalette.ColorRole.HighlightedText, T.FG_ON_ACCENT),
        (QPalette.ColorRole.Light, T.BG_ACTIVE),
        (QPalette.ColorRole.Midlight, T.BG_HOVER),
        (QPalette.ColorRole.Mid, T.BORDER_SUBTLE),
        (QPalette.ColorRole.Dark, T.BG_DEEP),
        (QPalette.ColorRole.Shadow, T.BG_DEEP),
    )
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        for role, hex_color in active_roles:
            pal.setColor(group, role, QColor(hex_color))

    disabled_roles: tuple[tuple[QPalette.ColorRole, str], ...] = (
        (QPalette.ColorRole.WindowText, T.FG_DISABLED),
        (QPalette.ColorRole.Text, T.FG_DISABLED),
        (QPalette.ColorRole.PlaceholderText, T.FG_DISABLED),
        (QPalette.ColorRole.ButtonText, T.FG_DISABLED),
        (QPalette.ColorRole.Base, T.BG_DEEP),
        (QPalette.ColorRole.Button, T.BG_RAISED),
        (QPalette.ColorRole.Highlight, T.BG_HOVER),
        (QPalette.ColorRole.HighlightedText, T.FG_DISABLED),
    )
    for role, hex_color in disabled_roles:
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(hex_color))

    return pal


def _paint_chevron(painter: QPainter, rect: QRect, *, up: bool, color: str) -> None:
    """在指定矩形居中绘制矢量折线箭头（任意 DPI 清晰锐利，无需 QtSvg）。"""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    cx = rect.center().x() + 0.5
    cy = rect.center().y() + 0.5
    dx = min(4.0, max(2.5, rect.width() * 0.20))
    dy = min(2.4, max(1.6, rect.height() * 0.13))

    pen = QPen(QColor(color), 1.8)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    if up:
        p1 = QPointF(cx - dx, cy + dy)
        p2 = QPointF(cx, cy - dy)
        p3 = QPointF(cx + dx, cy + dy)
    else:
        p1 = QPointF(cx - dx, cy - dy)
        p2 = QPointF(cx, cy + dy)
        p3 = QPointF(cx + dx, cy - dy)
    painter.drawPolyline([p1, p2, p3])
    painter.restore()


class CoopPeekStyle(QProxyStyle):
    """基于 Fusion 的令牌驱动 QProxyStyle：矢量勾选、箭头、24px 步进器与滚动条命中区。"""

    def __init__(self, base_style: QStyle | None = None) -> None:
        resolved = base_style if base_style is not None else QStyleFactory.create("Fusion")
        super().__init__(resolved)
        self.setObjectName("CoopPeekStyle")

    def pixelMetric(
        self,
        metric: QStyle.PixelMetric,
        option: QStyleOption | None = None,
        widget: QWidget | None = None,
    ) -> int:
        if metric in (
            QStyle.PixelMetric.PM_ScrollBarExtent,
            QStyle.PixelMetric.PM_ScrollBarSliderMin,
        ):
            return T.MIN_TARGET_SIZE
        return super().pixelMetric(metric, option, widget)

    def sizeFromContents(
        self,
        ct: QStyle.ContentsType,
        option: QStyleOption,
        contentsSize: QSize,
        widget: QWidget | None = None,
    ) -> QSize:
        size = super().sizeFromContents(ct, option, contentsSize, widget)  # type: ignore[arg-type]
        if ct == QStyle.ContentsType.CT_SpinBox:
            # 并排放置两个 >=24px 步进按钮：补足水平宽度并保证内部高度 >=24px
            min_w = contentsSize.width() + 2 * T.MIN_TARGET_SIZE + 12
            min_h = max(size.height(), T.MIN_TARGET_SIZE + 4)
            return QSize(max(size.width(), min_w), min_h)
        return size

    def _spinbox_rects(self, option: QStyleOptionSpinBox) -> tuple[QRect, QRect, QRect]:
        rect = option.rect
        frame = 1 if rect.height() >= T.MIN_TARGET_SIZE + 2 else 0
        inner = rect.adjusted(frame, frame, -frame, -frame)
        btn_w = T.MIN_TARGET_SIZE
        btn_h = max(T.MIN_TARGET_SIZE, inner.height())
        if btn_h > rect.height():
            btn_h = rect.height()
        btn_y = rect.top() + max(0, (rect.height() - btn_h) // 2)

        if option.direction == Qt.LayoutDirection.RightToLeft:
            up_rect = QRect(inner.left(), btn_y, btn_w, btn_h)
            down_rect = QRect(up_rect.right() + 1, btn_y, btn_w, btn_h)
            edit_left = down_rect.right() + 3
            edit_rect = QRect(
                edit_left,
                inner.top(),
                max(0, inner.right() - edit_left + 1),
                inner.height(),
            )
        else:
            up_rect = QRect(inner.right() - btn_w + 1, btn_y, btn_w, btn_h)
            down_rect = QRect(up_rect.left() - btn_w, btn_y, btn_w, btn_h)
            edit_w = max(0, down_rect.left() - inner.left() - 2)
            edit_rect = QRect(inner.left(), inner.top(), edit_w, inner.height())
        return edit_rect, down_rect, up_rect

    def _scrollbar_slider_rect(self, option: QStyleOptionSlider) -> QRect:
        groove = option.rect
        vertical = option.orientation == Qt.Orientation.Vertical
        groove_len = groove.height() if vertical else groove.width()
        if groove_len <= 0:
            return QRect()

        span = max(0, option.maximum - option.minimum)
        if span == 0:
            slider_len = groove_len
            slider_pos = 0
        else:
            page = max(1, option.pageStep)
            raw_len = int(round(groove_len * (page / float(span + page))))
            slider_len = min(groove_len, max(T.MIN_TARGET_SIZE, raw_len))
            avail = max(0, groove_len - slider_len)
            ratio = (option.sliderPosition - option.minimum) / float(span)
            ratio = min(1.0, max(0.0, ratio))
            slider_pos = int(round(avail * ratio))

        if vertical:
            return QRect(groove.left(), groove.top() + slider_pos, groove.width(), slider_len)
        return QRect(groove.left() + slider_pos, groove.top(), slider_len, groove.height())

    def subControlRect(
        self,
        cc: QStyle.ComplexControl,
        opt: QStyleOptionComplex,
        sc: QStyle.SubControl,
        widget: QWidget | None = None,
    ) -> QRect:
        if cc == QStyle.ComplexControl.CC_SpinBox and isinstance(opt, QStyleOptionSpinBox):
            edit_rect, down_rect, up_rect = self._spinbox_rects(opt)
            if sc == QStyle.SubControl.SC_SpinBoxUp:
                return up_rect
            if sc == QStyle.SubControl.SC_SpinBoxDown:
                return down_rect
            if sc == QStyle.SubControl.SC_SpinBoxEditField:
                return edit_rect
            if sc == QStyle.SubControl.SC_SpinBoxFrame:
                return opt.rect

        if cc == QStyle.ComplexControl.CC_ScrollBar and isinstance(opt, QStyleOptionSlider):
            if sc in (
                QStyle.SubControl.SC_ScrollBarAddLine,
                QStyle.SubControl.SC_ScrollBarSubLine,
            ):
                return QRect()
            if sc == QStyle.SubControl.SC_ScrollBarGroove:
                return opt.rect
            slider_rect = self._scrollbar_slider_rect(opt)
            if sc == QStyle.SubControl.SC_ScrollBarSlider:
                return slider_rect
            vertical = opt.orientation == Qt.Orientation.Vertical
            if sc == QStyle.SubControl.SC_ScrollBarSubPage:
                if vertical:
                    return QRect(
                        opt.rect.left(),
                        opt.rect.top(),
                        opt.rect.width(),
                        max(0, slider_rect.top() - opt.rect.top()),
                    )
                return QRect(
                    opt.rect.left(),
                    opt.rect.top(),
                    max(0, slider_rect.left() - opt.rect.left()),
                    opt.rect.height(),
                )
            if sc == QStyle.SubControl.SC_ScrollBarAddPage:
                if vertical:
                    top = slider_rect.bottom() + 1
                    return QRect(
                        opt.rect.left(),
                        top,
                        opt.rect.width(),
                        max(0, opt.rect.bottom() - top + 1),
                    )
                left = slider_rect.right() + 1
                return QRect(
                    left,
                    opt.rect.top(),
                    max(0, opt.rect.right() - left + 1),
                    opt.rect.height(),
                )

        return super().subControlRect(cc, opt, sc, widget)  # type: ignore[arg-type]

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        if element == QStyle.PrimitiveElement.PE_FrameFocusRect and isinstance(widget, QCheckBox):
            # QCheckBox 焦点环已在 PE_IndicatorCheckBox 中以高对比度绘制，避免重叠虚线框
            return

        if element == QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            if widget is not None and widget.metaObject().className() == "ToggleSwitch":
                super().drawPrimitive(element, option, painter, widget)
                return
            self._draw_checkbox_indicator(option, painter)
            return

        if element in (
            QStyle.PrimitiveElement.PE_IndicatorArrowDown,
            QStyle.PrimitiveElement.PE_IndicatorArrowUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinDown,
        ):
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            is_spin = element in (
                QStyle.PrimitiveElement.PE_IndicatorSpinUp,
                QStyle.PrimitiveElement.PE_IndicatorSpinDown,
            )
            if is_spin:
                painter.save()
                if enabled and (option.state & QStyle.StateFlag.State_Sunken):
                    painter.fillRect(option.rect, QColor(T.BG_ACTIVE))
                elif enabled and (option.state & QStyle.StateFlag.State_MouseOver):
                    painter.fillRect(option.rect, QColor(T.BG_HOVER))
                painter.setPen(QPen(QColor(T.DIVIDER), 1.0))
                x_div = option.rect.left()
                painter.drawLine(x_div, option.rect.top() + 3, x_div, option.rect.bottom() - 3)
                painter.restore()

            arrow_color = T.FG_SECONDARY if enabled else T.FG_DISABLED
            up = element in (
                QStyle.PrimitiveElement.PE_IndicatorArrowUp,
                QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            )
            _paint_chevron(painter, option.rect, up=up, color=arrow_color)
            return

        super().drawPrimitive(element, option, painter, widget)

    def _draw_checkbox_indicator(self, option: QStyleOption, painter: QPainter) -> None:
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        checked = bool(option.state & QStyle.StateFlag.State_On)
        tristate = bool(option.state & QStyle.StateFlag.State_NoChange)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus)

        if not enabled:
            bg_hex = T.BG_RAISED if (checked or tristate) else T.BG_DEEP
            border_hex = T.DIVIDER
            border_w = 1.0
        elif checked or tristate:
            bg_hex = T.ACCENT_HOVER if hovered else T.ACCENT
            if focused:
                border_hex = T.FOCUS_RING_ON_FILL
                border_w = float(T.FOCUS_RING_WIDTH)
            else:
                border_hex = T.ACCENT
                border_w = 1.0
        else:
            bg_hex = T.BG_INPUT
            if focused:
                border_hex = T.FOCUS_RING_COLOR
                border_w = float(T.FOCUS_RING_WIDTH)
            elif hovered:
                border_hex = T.ACCENT_TEXT
                border_w = 1.0
            else:
                border_hex = T.BORDER_INPUT
                border_w = 1.0

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        inset = border_w / 2.0
        box = QRectF(option.rect).adjusted(inset, inset, -inset, -inset)
        painter.setPen(QPen(QColor(border_hex), border_w))
        painter.setBrush(QColor(bg_hex))
        painter.drawRoundedRect(box, float(T.RADIUS_XS), float(T.RADIUS_XS))

        if checked or tristate:
            glyph_color = T.FG_ON_ACCENT if enabled else T.FG_DISABLED
            pen = QPen(QColor(glyph_color), max(2.0, box.width() * 0.13))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if checked:
                p1 = QPointF(box.left() + box.width() * 0.24, box.top() + box.height() * 0.53)
                p2 = QPointF(box.left() + box.width() * 0.43, box.top() + box.height() * 0.72)
                p3 = QPointF(box.left() + box.width() * 0.77, box.top() + box.height() * 0.30)
                painter.drawPolyline([p1, p2, p3])
            else:
                cy = box.center().y()
                painter.drawLine(
                    QPointF(box.left() + box.width() * 0.25, cy),
                    QPointF(box.right() - box.width() * 0.25, cy),
                )
        painter.restore()

    def drawComplexControl(
        self,
        control: QStyle.ComplexControl,
        option: QStyleOptionComplex,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        if control == QStyle.ComplexControl.CC_ScrollBar and isinstance(option, QStyleOptionSlider):
            slider_rect = self.subControlRect(
                QStyle.ComplexControl.CC_ScrollBar,
                option,
                QStyle.SubControl.SC_ScrollBarSlider,
                widget,
            )
            if not slider_rect.isValid() or slider_rect.isEmpty():
                return

            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            over_slider = bool(
                option.activeSubControls & QStyle.SubControl.SC_ScrollBarSlider
            ) and bool(
                option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_Sunken)
            )
            if not enabled:
                thumb_hex = T.FG_DISABLED
            elif over_slider:
                thumb_hex = T.FG_TERTIARY
            else:
                thumb_hex = T.BORDER_INPUT

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(thumb_hex))

            vertical = option.orientation == Qt.Orientation.Vertical
            if vertical:
                thumb_w = min(_SCROLLBAR_THUMB_THICKNESS, slider_rect.width())
                x = slider_rect.left() + (slider_rect.width() - thumb_w) / 2.0
                y = float(slider_rect.top() + _SCROLLBAR_THUMB_MARGIN)
                h = max(float(thumb_w), float(slider_rect.height() - 2 * _SCROLLBAR_THUMB_MARGIN))
                thumb_rect = QRectF(x, y, float(thumb_w), h)
            else:
                thumb_h = min(_SCROLLBAR_THUMB_THICKNESS, slider_rect.height())
                x = float(slider_rect.left() + _SCROLLBAR_THUMB_MARGIN)
                y = slider_rect.top() + (slider_rect.height() - thumb_h) / 2.0
                w = max(float(thumb_h), float(slider_rect.width() - 2 * _SCROLLBAR_THUMB_MARGIN))
                thumb_rect = QRectF(x, y, w, float(thumb_h))

            radius = _SCROLLBAR_THUMB_THICKNESS / 2.0
            painter.drawRoundedRect(thumb_rect, radius, radius)
            painter.restore()
            return

        super().drawComplexControl(control, option, painter, widget)

        if (
            control == QStyle.ComplexControl.CC_Slider
            and isinstance(option, QStyleOptionSlider)
            and bool(option.state & QStyle.StateFlag.State_HasFocus)
            and bool(option.state & QStyle.StateFlag.State_Enabled)
        ):
            handle = self.subControlRect(
                QStyle.ComplexControl.CC_Slider,
                option,
                QStyle.SubControl.SC_SliderHandle,
                widget,
            )
            if handle.isValid() and not handle.isEmpty():
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                outer = QRectF(handle).adjusted(-1.0, -1.0, 1.0, 1.0)
                painter.setPen(QPen(QColor(T.FOCUS_RING_COLOR), float(T.FOCUS_RING_WIDTH)))
                painter.drawEllipse(outer)
                inner = QRectF(handle).adjusted(1.0, 1.0, -1.0, -1.0)
                painter.setPen(QPen(QColor(T.FOCUS_RING_ON_FILL), float(T.FOCUS_RING_WIDTH)))
                painter.drawEllipse(inner)
                painter.restore()


def resolve_text_scale(text_scale: float | None = None) -> float:
    """解析并夹紧当前文本缩放倍率（[1.0, 2.0]）。"""
    raw = dpi.read_os_text_scale_factor() if text_scale is None else float(text_scale)
    if raw <= 0.0:
        return T.TEXT_SCALE_MIN
    return max(T.TEXT_SCALE_MIN, min(T.TEXT_SCALE_MAX, raw))


def scaled_pt(base_pt: float, text_scale: float | None = None) -> float:
    """按系统文本缩放倍率换算最终字号（pt）。"""
    return round(float(base_pt) * resolve_text_scale(text_scale), 2)


def _fmt_pt(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{text}pt"


def pick_ui_font_family() -> str:
    """从候选字体链里挑选系统已安装的第一个无衬线中文字体。"""
    if QApplication.instance() is None:
        return T.FONT_FAMILIES[0]
    try:
        available = set(QFontDatabase.families())
    except Exception:
        available = set()
    for fam in T.FONT_FAMILIES:
        if fam in available:
            return fam
    return T.FONT_FAMILIES[0]


def pick_mono_font_family() -> str:
    """挑选系统已安装的第一个等宽字体。"""
    if QApplication.instance() is None:
        return T.FONT_MONO_FAMILIES[0]
    try:
        available = set(QFontDatabase.families())
    except Exception:
        available = set()
    for fam in T.FONT_MONO_FAMILIES:
        if fam in available:
            return fam
    return T.FONT_MONO_FAMILIES[0]


def build_qss(*, text_scale: float | None = None) -> str:
    """从设计令牌与系统文本缩放倍率拼装完整 QSS 样式表（全量采用 pt 字号）。"""
    scale = resolve_text_scale(text_scale)
    fs_display = _fmt_pt(scaled_pt(T.FS_DISPLAY_PT, scale))
    fs_title = _fmt_pt(scaled_pt(T.FS_TITLE_PT, scale))
    fs_heading = _fmt_pt(scaled_pt(T.FS_HEADING_PT, scale))
    fs_body = _fmt_pt(scaled_pt(T.FS_BODY_PT, scale))
    fs_small = _fmt_pt(scaled_pt(T.FS_SMALL_PT, scale))
    fs_tiny = _fmt_pt(scaled_pt(T.FS_TINY_PT, scale))
    mono = pick_mono_font_family()
    return f"""
QWidget {{
    background-color: {T.BG_BASE};
    color: {T.FG_PRIMARY};
    font-size: {fs_body};
}}

QDialog {{
    background-color: {T.BG_BASE};
    color: {T.FG_PRIMARY};
}}

QLabel {{
    background: transparent;
    color: {T.FG_PRIMARY};
}}

QLabel[role="title"] {{
    font-size: {fs_title};
    font-weight: 700;
    color: {T.FG_PRIMARY};
}}

QLabel[role="display"] {{
    font-size: {fs_display};
    font-weight: 700;
    color: {T.FG_PRIMARY};
}}

QLabel[role="heading"] {{
    font-size: {fs_heading};
    font-weight: 600;
    color: {T.FG_PRIMARY};
}}

QLabel[role="section-cap"] {{
    font-size: {fs_small};
    font-weight: 700;
    color: {T.FG_TERTIARY};
}}

QLabel[role="muted"] {{
    font-size: {fs_small};
    color: {T.FG_SECONDARY};
}}

QLabel[role="hint"] {{
    font-size: {fs_small};
    color: {T.FG_TERTIARY};
}}

QLabel[role="small-bold"] {{
    font-size: {fs_small};
    font-weight: 700;
}}

QLabel[role="tiny"] {{
    font-size: {fs_tiny};
    font-weight: 700;
}}

QLabel[role="rail-badge"] {{
    background-color: {T.DANGER};
    color: {T.FG_ON_ACCENT};
    border: 1px solid {T.BG_DEEP};
    border-radius: 8px;
    font-size: {fs_tiny};
    font-weight: 800;
}}

QFrame[role="rail-indicator"] {{
    background-color: {T.ACCENT_TEXT};
    border-radius: 2px;
}}

QLabel[role="brand-badge"] {{
    font-size: {fs_heading};
    font-weight: 800;
}}

QLabel[role="mono"] {{
    font-family: "{mono}";
    font-size: {fs_small};
    color: {T.FG_SECONDARY};
}}

QLabel[role="accent"] {{
    color: {T.ACCENT_TEXT};
    font-weight: 600;
}}

QLabel[role="row-title"] {{
    color: {T.FG_PRIMARY};
    font-weight: 500;
}}

PillBadge {{
    font-size: {fs_small};
    font-weight: 600;
}}

QFrame[role="rail"] {{
    background-color: {T.BG_DEEP};
    border-right: 1px solid {T.DIVIDER};
}}

QFrame[role="sidebar"] {{
    background-color: {T.BG_SIDEBAR};
    border-right: 1px solid {T.DIVIDER};
}}

QFrame[role="topbar"] {{
    background-color: {T.BG_SIDEBAR};
    border-bottom: 1px solid {T.DIVIDER};
}}

QFrame[role="statusbar"] {{
    background-color: {T.BG_DEEP};
    border-top: 1px solid {T.DIVIDER};
}}

QFrame[role="dock"] {{
    background-color: {T.BG_DEEP};
    border-top: 1px solid {T.DIVIDER};
}}

QFrame[role="log-drawer"] {{
    background-color: {T.BG_SIDEBAR};
    border-top: 1px solid {T.DIVIDER};
}}

QWidget#splash-window {{
    background-color: {T.BG_DEEP};
    border: 1px solid {T.BORDER_SUBTLE};
}}

QWidget[role="transparent"] {{
    background: transparent;
}}

QFrame[role="card"] {{
    background-color: {T.BG_RAISED};
    border: 1px solid {T.BORDER_SUBTLE};
    border-radius: {T.RADIUS_MD}px;
}}

QFrame[role="empty-card"] {{
    background-color: {T.BG_RAISED};
    border: 1px solid {T.BORDER_SUBTLE};
    border-radius: {T.RADIUS_LG}px;
}}

QFrame[role="invite-banner"] {{
    background-color: {T.ACCENT_MUTED};
    border: 1px solid {T.BORDER_FOCUS};
    border-radius: {T.RADIUS_MD}px;
}}

QFrame[role="auth-banner"], QFrame[role="kick-banner"], QFrame[role="tls-banner"] {{
    background-color: {T.TONE_ERROR_BG};
    border: 1px solid {T.STATUS_ERROR};
    border-radius: {T.RADIUS_MD}px;
}}

QFrame[role="tls-banner"][tone="busy"] {{
    background-color: {T.TONE_BUSY_BG};
    border: 1px solid {T.STATUS_BUSY};
    border-radius: {T.RADIUS_MD}px;
}}

QFrame[role="fp-box"] {{
    background-color: {T.BG_INPUT};
    border: 1px solid {T.BORDER_SUBTLE};
    border-radius: {T.RADIUS_MD}px;
}}

QFrame[role="fp-box-highlight"] {{
    background-color: {T.BG_INPUT};
    border: 1px solid {T.STATUS_BUSY};
    border-radius: {T.RADIUS_MD}px;
}}

QFrame[role="warning-banner"] {{
    background-color: {T.TONE_BUSY_BG};
    border: 1px solid {T.STATUS_BUSY};
    border-radius: {T.RADIUS_MD}px;
}}

QFrame[role="row"], QAbstractButton[role="row"] {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: {T.RADIUS_SM}px;
    padding: 1px;
}}

QFrame[role="row"]:hover, QAbstractButton[role="row"]:hover {{
    background-color: {T.BG_HOVER};
}}

QFrame[role="row"][selected="true"],
QAbstractButton[role="row"][selected="true"],
QAbstractButton[role="row"]:checked {{
    background-color: {T.ACCENT_MUTED};
    border: 1px solid {T.BORDER_FOCUS};
    padding: 1px;
}}

QFrame[role="row"]:focus,
QAbstractButton[role="row"]:focus {{
    background-color: {T.BG_HOVER};
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 0px;
}}

QFrame[role="row"][selected="true"]:focus,
QAbstractButton[role="row"][selected="true"]:focus,
QAbstractButton[role="row"]:checked:focus {{
    background-color: {T.ACCENT_MUTED};
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
    padding: 0px;
}}

QFrame[role="divider"] {{
    background-color: {T.DIVIDER};
    max-height: 1px;
    min-height: 1px;
}}

QPushButton {{
    background-color: {T.BG_HOVER};
    color: {T.FG_PRIMARY};
    border: 1px solid {T.BORDER_CONTROL};
    border-radius: {T.RADIUS_SM}px;
    padding: 6px 12px;
    font-weight: 500;
    min-width: {T.MIN_TARGET_SIZE}px;
    min-height: {T.MIN_TARGET_SIZE}px;
}}

QPushButton:hover {{
    background-color: {T.BG_ACTIVE};
    border-color: {T.BORDER_CONTROL_HOVER};
}}

QPushButton:pressed {{
    background-color: {T.BG_RAISED};
}}

QPushButton:disabled {{
    background-color: {T.BG_RAISED};
    color: {T.FG_DISABLED};
    border-color: {T.DIVIDER};
}}

QPushButton:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 5px 11px;
}}

QPushButton[variant="primary"] {{
    background-color: {T.ACCENT};
    color: {T.FG_ON_ACCENT};
    border: 1px solid {T.ACCENT};
    font-weight: 600;
}}

QPushButton[variant="primary"]:hover {{
    background-color: {T.ACCENT_HOVER};
    border-color: {T.ACCENT_HOVER};
}}

QPushButton[variant="primary"]:pressed {{
    background-color: {T.ACCENT_PRESSED};
}}

QPushButton[variant="primary"]:disabled, QPushButton[variant="danger"]:disabled {{
    background-color: {T.BG_RAISED};
    color: {T.FG_DISABLED};
    border: 1px solid {T.DIVIDER};
}}

QPushButton[variant="danger"] {{
    background-color: {T.DANGER};
    color: {T.FG_ON_ACCENT};
    border: 1px solid {T.DANGER};
    font-weight: 600;
}}

QPushButton[variant="danger"]:hover {{
    background-color: {T.DANGER_HOVER};
}}

QPushButton[variant="danger"]:pressed {{
    background-color: {T.DANGER_PRESSED};
}}

QPushButton[variant="primary"]:focus,
QPushButton[variant="danger"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
    padding: 5px 11px;
}}

QPushButton[variant="ghost"] {{
    background-color: transparent;
    color: {T.FG_SECONDARY};
    border: 1px solid transparent;
    padding: 4px 8px;
    min-width: {T.MIN_TARGET_SIZE}px;
    min-height: {T.MIN_TARGET_SIZE}px;
}}

QPushButton[variant="ghost"]:hover {{
    background-color: {T.BG_HOVER};
    color: {T.FG_PRIMARY};
}}

QPushButton[variant="ghost"]:pressed {{
    background-color: {T.BG_ACTIVE};
    color: {T.FG_PRIMARY};
}}

QPushButton[variant="ghost"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 3px 7px;
}}

QPushButton[variant="row-action"] {{
    background-color: transparent;
    color: {T.ACCENT_TEXT};
    border: 1px solid transparent;
    border-radius: {T.RADIUS_XS}px;
    padding: 4px 8px;
    font-size: {fs_small};
    font-weight: 500;
    min-width: {T.MIN_TARGET_SIZE}px;
    min-height: {T.MIN_TARGET_SIZE}px;
}}

QPushButton[variant="row-action"]:hover {{
    background-color: {T.BG_HOVER};
    color: {T.FG_PRIMARY};
}}

QPushButton[variant="row-action"]:pressed {{
    background-color: {T.BG_ACTIVE};
    color: {T.FG_PRIMARY};
}}

QPushButton[variant="row-action"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 3px 7px;
}}

QPushButton[variant="overlay-quick"] {{
    background-color: {T.BG_HOVER};
    color: {T.FG_PRIMARY};
    border: 1px solid transparent;
    border-radius: {T.RADIUS_XS}px;
    padding: 1px 6px;
    font-size: {fs_tiny};
    font-weight: 500;
    min-width: {T.MIN_TARGET_SIZE}px;
    min-height: {T.MIN_TARGET_SIZE}px;
}}

QPushButton[variant="overlay-quick"]:hover {{
    background-color: {T.BG_ACTIVE};
    border-color: {T.BORDER_CONTROL_HOVER};
}}

QPushButton[variant="overlay-quick"]:pressed {{
    background-color: {T.BG_RAISED};
    border-color: {T.BORDER_CONTROL};
}}

QPushButton[variant="overlay-quick"]:checked {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.BORDER_FOCUS};
    font-weight: 600;
}}

QPushButton[variant="overlay-quick"]:checked:hover {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.BORDER_FOCUS};
    font-weight: 600;
}}

QPushButton[variant="overlay-quick"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 0px 5px;
}}

QPushButton[variant="overlay-quick"]:checked:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
    padding: 0px 5px;
}}

QPushButton[variant="pill"] {{
    background-color: {T.BG_INPUT};
    color: {T.FG_SECONDARY};
    border: 1px solid {T.BORDER_CONTROL};
    border-radius: {T.RADIUS_SM}px;
    padding: 5px 10px;
}}

QPushButton[variant="pill"]:hover {{
    background-color: {T.BG_HOVER};
    color: {T.FG_PRIMARY};
}}

QPushButton[variant="pill"]:checked {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.BORDER_FOCUS};
    font-weight: 600;
}}

QPushButton[variant="pill"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 4px 9px;
}}

QPushButton[variant="pill"]:checked:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
    padding: 4px 9px;
}}

QPushButton[variant="nav"] {{
    background-color: transparent;
    color: {T.FG_SECONDARY};
    border: 1px solid transparent;
    border-radius: {T.RADIUS_SM}px;
    padding: 8px 12px;
    text-align: left;
    font-weight: 500;
}}

QPushButton[variant="nav"]:hover {{
    background-color: {T.BG_HOVER};
    color: {T.FG_PRIMARY};
}}

QPushButton[variant="nav"]:checked {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.BORDER_FOCUS};
    font-weight: 600;
}}

QPushButton[variant="nav"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 7px 11px;
}}

QPushButton[variant="nav"]:checked:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
    padding: 7px 11px;
}}

QPushButton[variant="rail-icon"] {{
    background-color: {T.BG_RAISED};
    color: {T.FG_SECONDARY};
    border: 1px solid {T.BORDER_CONTROL};
    border-radius: 18px;
    font-weight: 700;
    font-size: {fs_heading};
    padding: 0px;
}}

QPushButton[variant="rail-icon"]:hover {{
    background-color: {T.BG_ACTIVE};
    color: {T.FG_PRIMARY};
    border-radius: 12px;
}}

QPushButton[variant="rail-icon"]:checked {{
    background-color: {T.ACCENT};
    color: {T.FG_ON_ACCENT};
    border: 1px solid {T.ACCENT_TEXT};
    border-radius: 12px;
}}

QPushButton[variant="rail-icon"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
}}

QPushButton[variant="rail-icon"]:checked:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
}}

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit {{
    background-color: {T.BG_INPUT};
    color: {T.FG_PRIMARY};
    border: 1px solid {T.BORDER_INPUT};
    border-radius: {T.RADIUS_SM}px;
    padding: 6px 10px;
    selection-background-color: {T.ACCENT};
    selection-color: {T.FG_ON_ACCENT};
    placeholder-text-color: {T.FG_TERTIARY};
}}

QLineEdit[role="mono-readonly"] {{
    font-family: "{mono}";
    font-size: {fs_small};
    color: {T.FG_PRIMARY};
    background-color: {T.BG_INPUT};
    border: 1px solid {T.BORDER_SUBTLE};
    border-radius: {T.RADIUS_SM}px;
    padding: 6px 10px;
}}

QLineEdit[role="mono-readonly"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.BORDER_FOCUS};
    padding: 5px 9px;
}}

QSpinBox, QDoubleSpinBox {{
    min-height: {T.MIN_TARGET_SIZE}px;
    padding: 2px 4px 2px 8px;
}}

QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: center right;
    width: {T.MIN_TARGET_SIZE}px;
    height: {T.MIN_TARGET_SIZE}px;
    right: 1px;
}}

QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: center right;
    width: {T.MIN_TARGET_SIZE}px;
    height: {T.MIN_TARGET_SIZE}px;
    right: {T.MIN_TARGET_SIZE + 1}px;
}}

QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 5px 9px;
}}

QSpinBox:focus, QDoubleSpinBox:focus {{
    padding: 1px 3px 1px 7px;
}}

QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled, QPlainTextEdit:disabled {{
    color: {T.FG_DISABLED};
    background-color: {T.BG_DEEP};
    border-color: {T.DIVIDER};
}}

QLineEdit[recording="true"] {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: {T.FOCUS_RING_WIDTH}px solid {T.BORDER_FOCUS};
    padding: 5px 9px;
    font-weight: 600;
}}

QLineEdit[conflict="true"] {{
    background-color: {T.TONE_ERROR_BG};
    border: 1px solid {T.STATUS_ERROR};
}}

QLineEdit[conflict="true"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.STATUS_ERROR};
    padding: 5px 9px;
}}

QLineEdit[recording="true"][conflict="true"] {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: {T.FOCUS_RING_WIDTH}px solid {T.BORDER_FOCUS};
    padding: 5px 9px;
    font-weight: 600;
}}

QPlainTextEdit[role="log"] {{
    font-family: "{mono}";
    font-size: {fs_small};
    background-color: {T.BG_DEEP};
    color: {T.FG_SECONDARY};
    border: 1px solid {T.DIVIDER};
    border-radius: {T.RADIUS_SM}px;
    padding: 6px 8px;
}}

QPlainTextEdit[role="log"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 5px 7px;
}}

QComboBox::drop-down {{
    width: {T.MIN_TARGET_SIZE}px;
}}

QComboBox QAbstractItemView {{
    background-color: {T.BG_RAISED};
    color: {T.FG_PRIMARY};
    border: 1px solid {T.BORDER_INPUT};
    selection-background-color: {T.ACCENT_MUTED};
    selection-color: {T.ACCENT_TEXT};
}}

QComboBox QAbstractItemView:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
}}

QComboBox QAbstractItemView::item:selected {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.FOCUS_RING_COLOR};
}}

QListWidget {{
    background-color: {T.BG_INPUT};
    color: {T.FG_PRIMARY};
    border: 1px solid {T.BORDER_INPUT};
    border-radius: {T.RADIUS_SM}px;
    padding: 4px;
}}

QListWidget:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 3px;
}}

QListWidget::item {{
    padding: 6px 8px;
    border: 1px solid transparent;
    border-radius: {T.RADIUS_XS}px;
}}

QListWidget::item:hover {{
    background-color: {T.BG_HOVER};
}}

QListWidget::item:selected {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.FOCUS_RING_COLOR};
}}

QCheckBox {{
    spacing: 8px;
    color: {T.FG_PRIMARY};
    background: transparent;
    min-height: {T.MIN_TARGET_SIZE}px;
}}

ToggleSwitch {{
    min-width: 44px;
    min-height: 28px;
}}

QCheckBox::indicator {{
    width: 18px;
    height: 18px;
}}

QCheckBox::indicator:focus {{
    width: 18px;
    height: 18px;
}}

QCheckBox::indicator:checked:focus {{
    width: 18px;
    height: 18px;
}}

QSlider:horizontal {{
    min-height: {T.MIN_TARGET_SIZE}px;
}}

QSlider::groove:horizontal {{
    height: 4px;
    background-color: {T.BORDER_INPUT};
    border-radius: 2px;
}}

QSlider::sub-page:horizontal {{
    background-color: {T.ACCENT};
    border-radius: 2px;
}}

QSlider::handle:horizontal {{
    background-color: {T.FG_PRIMARY};
    border: 2px solid {T.ACCENT};
    width: 20px;
    height: 20px;
    margin: -10px 0;
    border-radius: 12px;
}}

QSlider::handle:horizontal:hover {{
    background-color: {T.FG_ON_ACCENT};
    border-color: {T.ACCENT_TEXT};
}}

QSlider::handle:horizontal:focus {{
    background-color: {T.ACCENT};
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
}}

QScrollArea {{
    border: none;
    background: transparent;
}}

QScrollBar:vertical {{
    background: transparent;
    width: {T.MIN_TARGET_SIZE}px;
    margin: 0px;
}}

QScrollBar::handle:vertical {{
    background-color: {T.BORDER_INPUT};
    background-clip: content;
    padding: 2px 8px;
    border-radius: 4px;
    min-height: {T.MIN_TARGET_SIZE}px;
}}

QScrollBar::handle:vertical:hover {{
    background-color: {T.FG_TERTIARY};
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QScrollBar:horizontal {{
    background: transparent;
    height: {T.MIN_TARGET_SIZE}px;
    margin: 0px;
}}

QScrollBar::handle:horizontal {{
    background-color: {T.BORDER_INPUT};
    background-clip: content;
    padding: 8px 2px;
    border-radius: 4px;
    min-width: {T.MIN_TARGET_SIZE}px;
}}

QScrollBar::handle:horizontal:hover {{
    background-color: {T.FG_TERTIARY};
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

QTabWidget::pane {{
    border: 1px solid {T.BORDER_SUBTLE};
    border-radius: {T.RADIUS_SM}px;
    background-color: {T.BG_RAISED};
}}

QTabWidget QWidget[role="tab-body"] {{
    background-color: {T.BG_RAISED};
}}

QTabBar::tab {{
    background-color: {T.BG_INPUT};
    color: {T.FG_SECONDARY};
    border: 1px solid {T.BORDER_CONTROL};
    border-bottom: none;
    border-top-left-radius: {T.RADIUS_SM}px;
    border-top-right-radius: {T.RADIUS_SM}px;
    padding: 6px 16px;
    margin-right: 4px;
}}

QTabBar::tab:selected {{
    background-color: {T.BG_RAISED};
    color: {T.ACCENT_TEXT};
    font-weight: 600;
}}

QTabBar::tab:focus,
QTabBar::tab:selected:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    border-bottom: none;
    padding: 5px 15px 6px 15px;
}}

QMenu {{
    background-color: {T.BG_RAISED};
    color: {T.FG_PRIMARY};
    border: 1px solid {T.BORDER_SUBTLE};
    border-radius: {T.RADIUS_SM}px;
    padding: 4px 0px;
    font-size: {fs_body};
}}

QMenu::item {{
    background-color: transparent;
    color: {T.FG_PRIMARY};
    padding: 6px 12px;
    min-height: {T.MIN_TARGET_SIZE}px;
}}

QMenu::item:selected {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
}}

QMenu::item:disabled {{
    color: {T.FG_DISABLED};
}}

QMenu::separator {{
    height: 1px;
    background-color: {T.DIVIDER};
    margin: 4px 8px;
}}

QToolTip {{
    background-color: {T.BG_DEEP};
    color: {T.FG_PRIMARY};
    border: 1px solid {T.BORDER_INPUT};
    border-radius: {T.RADIUS_XS}px;
    padding: 4px 8px;
    font-size: {fs_small};
}}
"""


def apply_theme(app: QApplication, *, text_scale: float | None = None) -> None:
    """为 QApplication 应用共享 QProxyStyle、暗色 QPalette、系统缩放后的点值字体与完整 QSS。"""
    # 先回收已失效的 Python 控件循环引用，再在切换全局 QStyle/QSS 期间暂停循环 GC，
    # 防止 Qt 遍历 allWidgets() 快照回调 Python 样式方法时触发 GC 释放控件引发悬垂指针崩溃。
    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        if app.property("_cooppeek_style_name") != "CoopPeekStyle":
            style = CoopPeekStyle()
            app.setStyle(style)
            app.setProperty("_cooppeek_style_name", style.objectName())
        app.setPalette(build_palette())
        scale = resolve_text_scale(text_scale)
        fam = pick_ui_font_family()
        font = QFont(fam)
        font.setPointSizeF(scaled_pt(T.FS_BODY_PT, scale))
        app.setFont(font)
        qss = build_qss(text_scale=scale)
        if app.styleSheet() != qss:
            app.setStyleSheet(qss)
    finally:
        if gc_was_enabled:
            gc.enable()
