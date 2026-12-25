# -*- coding: utf-8 -*-
"""全局 QSS 主题拼装与字体回退链（全部色值来自 tokens.py）。"""

from __future__ import annotations

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from cooppeek.ui import dpi
from cooppeek.ui import tokens as T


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
    font-size: {fs_tiny};
    font-weight: 800;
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

QFrame[role="auth-banner"] {{
    background-color: {T.TONE_ERROR_BG};
    border: 1px solid {T.STATUS_ERROR};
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

QPushButton[variant="overlay-quick"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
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

QPushButton[variant="pill"][active="true"] {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.BORDER_FOCUS};
    font-weight: 600;
}}

QPushButton[variant="pill"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 4px 9px;
}}

QPushButton[variant="pill"][active="true"]:focus {{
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

QPushButton[variant="nav"][active="true"] {{
    background-color: {T.ACCENT_MUTED};
    color: {T.ACCENT_TEXT};
    border: 1px solid {T.BORDER_FOCUS};
    font-weight: 600;
}}

QPushButton[variant="nav"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 7px 11px;
}}

QPushButton[variant="nav"][active="true"]:focus {{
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

QPushButton[variant="rail-icon"][active="true"] {{
    background-color: {T.ACCENT};
    color: {T.FG_ON_ACCENT};
    border: 1px solid {T.ACCENT_TEXT};
    border-radius: 12px;
}}

QPushButton[variant="rail-icon"]:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
}}

QPushButton[variant="rail-icon"][active="true"]:focus {{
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
}}

QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
    padding: 5px 9px;
}}

QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{
    color: {T.FG_DISABLED};
    background-color: {T.BG_DEEP};
    border-color: {T.DIVIDER};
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
    border: none;
    width: 24px;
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
    border-radius: 4px;
    border: 1px solid {T.BORDER_INPUT};
    background-color: {T.BG_INPUT};
}}

QCheckBox::indicator:hover {{
    border-color: {T.ACCENT_TEXT};
}}

QCheckBox::indicator:checked {{
    background-color: {T.ACCENT};
    border-color: {T.ACCENT};
}}

QCheckBox::indicator:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
}}

QCheckBox::indicator:checked:focus {{
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_ON_FILL};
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
    background-color: {T.FG_ON_ACCENT};
    border: {T.FOCUS_RING_WIDTH}px solid {T.FOCUS_RING_COLOR};
}}

QScrollArea {{
    border: none;
    background: transparent;
}}

QScrollBar:vertical {{
    background: transparent;
    width: 7px;
    margin: 2px 1px;
}}

QScrollBar::handle:vertical {{
    background-color: {T.BORDER_INPUT};
    border-radius: 3px;
    min-height: 24px;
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
    height: 7px;
}}

QScrollBar::handle:horizontal {{
    background-color: {T.BORDER_INPUT};
    border-radius: 3px;
    min-width: 24px;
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
    """为 QApplication 应用系统缩放后的点值字体与完整 QSS。"""
    scale = resolve_text_scale(text_scale)
    fam = pick_ui_font_family()
    font = QFont(fam)
    font.setPointSizeF(scaled_pt(T.FS_BODY_PT, scale))
    app.setFont(font)
    app.setStyleSheet(build_qss(text_scale=scale))
