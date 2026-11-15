# -*- coding: utf-8 -*-
"""主题：由 `ui.tokens` 拼装 QSS + 应用级字体/QPalette。

设计约束（都是踩过坑的口径）
------------------------------
1. **QSS 里不出现新的色值字面量**。所有颜色来自 tokens，拼装函数只做字符串组合。
   否则"改一个主题色要翻 20 处"的老问题会从 Tk 原样搬到 Qt。
2. **字体族校验**：Qt 的 family 匹配比 Tk 严格。`QFont("Microsoft YaHei")` 在
   某些系统上会静默回退到衬线字体，中文立刻变难看。这里用 QFontDatabase 实测
   可用族名，取第一个命中的；全不命中时保留 Qt 默认（并记日志，便于排查）。
3. **不在此模块 import PySide6.QtWidgets 的实例**：只 import 模块，不在 import 期
   创建 QApplication——测试会用 offscreen 平台自行创建，重复创建会崩。
"""
import logging

from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette

import ui.tokens as T

log = logging.getLogger(__name__)


# ------------------------------- 字体 -------------------------------


def resolve_family(candidates):
    """从候选族名里取第一个当前系统真实存在的；全不存在时返回空串。

    必须实测而不是硬写：Tk 会把 "Microsoft YaHei" 解析成「微软雅黑」，Qt 不会做
    这种中文别名映射。写死单名一旦取不到，Qt 回退衬线字体，整套中文排版会崩，
    而这类回退**没有任何报错**——只能在视觉上发现，太晚。
    """
    available = set(QFontDatabase.families())
    for name in candidates:
        if name in available:
            return name
    return ""


def ui_font(size_px, bold=False, mono=False):
    """构造一个 QFont：按像素指定字号 + 已解析的字体族。

    用 `setPixelSize` 而不是 `setPointSize`：Qt 的 point size 会再乘一次 DPI 比例，
    在 125%/150% 缩放下比我们 `tokens` 里的像素阶梯大一档，导致精心定的
    15/13/12 阶梯失效。像素口径与 DPI 缩放解耦，行为可预测。
    """
    family = resolve_family(T.FONT_MONO_FAMILIES if mono else T.FONT_FAMILIES)
    font = QFont()
    if family:
        font.setFamily(family)
    font.setPixelSize(int(size_px))
    if bold:
        # DemiBold 而非 Bold：Bold 在微软雅黑上偏重，用作 13px 分组标题会糊成一团。
        font.setWeight(QFont.Weight.DemiBold)
    return font


def apply_app_font(app):
    """把基础字体设为 app 全局默认，并把族名记下来供 QSS 使用。

    返回实际使用的族名（可能是空串 = Qt 默认）。空串时 QSS 里不写 font-family，
    让 Qt 自己决定，避免写出一个不存在的族名导致整体回退。
    """
    family = resolve_family(T.FONT_FAMILIES)
    font = ui_font(T.FS_BODY)
    app.setFont(font)
    if not family:
        log.warning("未找到任何首选中文字体族（%s），将使用 Qt 默认字体，中文观感可能异常",
                    "、".join(T.FONT_FAMILIES))
    return family


def apply_palette(app):
    """设置 QPalette：让**非 QSS 覆盖**的部件（原生菜单、滚动条内部、工具提示）也走深色。

    只用 QSS 不够：QMenu/QToolTip 这类由原生或内部绘制的地方不吃 item QSS，
    在浅色系统主题下会白底黑字，一弹出来就"破功"。
    """
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(T.BG_BASE))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(T.FG_PRIMARY))
    pal.setColor(QPalette.ColorRole.Base, QColor(T.BG_INPUT))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(T.BG_RAISED))
    pal.setColor(QPalette.ColorRole.Text, QColor(T.FG_PRIMARY))
    pal.setColor(QPalette.ColorRole.Button, QColor(T.BG_RAISED))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(T.FG_PRIMARY))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(T.ACCENT_MUTED))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(T.FG_PRIMARY))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(T.BG_RAISED))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(T.FG_PRIMARY))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(T.FG_TERTIARY))
    app.setPalette(pal)


# ------------------------------- QSS -------------------------------


def build_qss(family=""):
    """拼装全局 QSS。`family` 为空时不写 font-family（交给 Qt 默认）。

    为什么不用 QSS 文件资源
    -----------------------
    打包后资源路径要额外处理（spec datas / _MEIPASS），而本项目的主题**只有一套**、
    且必须与 tokens 保持强一致。用 Python 拼装可以让"改令牌 -> 改样式"是同一处
    编译期约束；外置文件反而引入"文件没打进包"这类只在安装后才发现的问题。
    """
    fg = T.FG_PRIMARY
    dim = T.FG_SECONDARY
    faint = T.FG_TERTIARY
    bg = T.BG_BASE
    raised = T.BG_RAISED
    hover = T.BG_HOVER
    accent = T.ACCENT
    accent_hover = T.ACCENT_HOVER
    accent_pressed = T.ACCENT_PRESSED
    on_accent = T.FG_ON_ACCENT
    radius = T.RADIUS_MD
    div = T.DIVIDER

    ff = "font-family: '%s';" % family if family else ""
    mono = resolve_family(T.FONT_MONO_FAMILIES)
    ff_mono = "font-family: '%s';" % mono if mono else ""

    return """
/* ===== 基础 ===== */
QWidget {
    background: transparent;
    color: %(fg)s;
    %(ff)s
    font-size: %(fs_body)dpx;
}
QMainWindow, QDialog, #RootSurface {
    background: %(bg)s;
}

/* ===== 文字层级（靠字重与字号，不靠颜色堆叠）===== */
QLabel#Title       { font-size: %(fs_title)dpx; font-weight: 600; color: %(fg)s; }
QLabel#Heading     { font-size: %(fs_heading)dpx; font-weight: 600; color: %(fg)s; }
QLabel#Body        { font-size: %(fs_body)dpx; color: %(fg)s; }
QLabel#Secondary   { font-size: %(fs_small)dpx; color: %(dim)s; }
QLabel#Tertiary    { font-size: %(fs_small)dpx; color: %(faint)s; }
QLabel#Tiny        { font-size: %(fs_tiny)dpx; color: %(faint)s; }
QLabel#Mono        { %(ff_mono)s font-size: %(fs_small)dpx; color: %(dim)s; }
QLabel#AccentText  { font-size: %(fs_small)dpx; color: %(accent_text)s; }
QLabel:disabled    { color: %(fg_disabled)s; }

/* ===== 卡片：无边框，靠底色层级 ===== */
QFrame#Card {
    background: %(raised)s;
    border: none;
    border-radius: %(radius)dpx;
}
QFrame#CardFlat {
    background: %(raised)s;
    border: none;
}
QFrame#Sidebar {
    background: %(bg)s;
}
QFrame#IconRail {
    background: %(bg_deep)s;
}
QFrame#Divider {
    background: %(div)s;
    max-height: 1px;
    min-height: 1px;
}

/* ===== 按钮：默认是"安静的表面"，只有 Primary 用强调色 ===== */
QPushButton {
    background: %(raised)s;
    color: %(fg)s;
    border: none;
    border-radius: %(radius_sm)dpx;
    padding: 7px 14px;
    font-size: %(fs_body)dpx;
}
QPushButton:hover   { background: %(hover)s; }
QPushButton:pressed { background: %(bg_pressed)s; }
QPushButton:disabled { color: %(fg_disabled)s; background: %(raised)s; }

QPushButton#Primary {
    background: %(accent)s;
    color: %(on_accent)s;
    font-weight: 600;
}
QPushButton#Primary:hover   { background: %(accent_hover)s; }
QPushButton#Primary:pressed { background: %(accent_pressed)s; }
QPushButton#Primary:disabled { background: %(accent_muted)s; color: %(fg_disabled)s; }

QPushButton#Ghost {
    background: transparent;
    color: %(dim)s;
    padding: 7px 10px;
}
QPushButton#Ghost:hover { background: %(hover)s; color: %(fg)s; }

QPushButton#IconButton {
    background: transparent;
    border-radius: %(radius_sm)dpx;
    padding: 6px;
}
QPushButton#IconButton:hover { background: %(hover)s; }

/* ===== 输入 ===== */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background: %(input)s;
    color: %(fg)s;
    /* 必须有边框：input(#0F0F14) 与卡片底 raised(#1A1A21) 的对比度只有 1.1:1，
       纯靠底色层级在深色主题里等于看不见输入框——实测共享端"传输/采集"两页的
       监听地址、fps、质量、缩放系数与纯文本标签混在一起，用户分不清哪些能编辑。
       同一份 QSS 里 QCheckBox::indicator 带了 1px 边框，所以复选框一眼可见，
       而输入框"消失"，这个对照本身就说明缺的是边框而不是配色。 */
    border: 1px solid %(div)s;
    border-radius: %(radius_sm)dpx;
    padding: 6px 10px;
    selection-background-color: %(accent_muted)s;
    selection-color: %(fg)s;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    background: %(input_focus)s;
    border-color: %(accent_text)s;
}
QLineEdit:disabled { color: %(fg_disabled)s; }
QComboBox::drop-down { border: none; width: 20px; }
QComboBox QAbstractItemView {
    background: %(raised)s;
    color: %(fg)s;
    border: none;
    border-radius: %(radius_sm)dpx;
    selection-background-color: %(accent_muted)s;
    outline: none;
    padding: 4px;
}

/* ===== 复选 ===== */
QCheckBox { spacing: 8px; color: %(dim)s; font-size: %(fs_small)dpx; }
QCheckBox::indicator {
    width: 14px; height: 14px;
    border-radius: 4px;
    background: %(input)s;
    border: 1px solid %(div)s;
}
QCheckBox::indicator:checked { background: %(accent)s; border-color: %(accent)s; }
QCheckBox::indicator:hover   { border-color: %(accent_text)s; }

/* ===== 滑杆：细轨、圆钮、无刻度 ===== */
QSlider::groove:horizontal {
    height: 4px;
    background: %(input)s;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: %(accent)s;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    width: 12px; height: 12px;
    margin: -5px 0;
    border-radius: 6px;
    background: %(accent)s;
}
QSlider::handle:horizontal:hover { background: %(accent_text)s; }

/* ===== 滚动条：去箭头、极细 ===== */
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: %(scroll_thumb)s;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover { background: %(scroll_thumb_hover)s; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: %(scroll_thumb)s;
    border-radius: 4px;
    min-width: 24px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }

/* ===== 菜单 / 提示 ===== */
QMenu {
    background: %(raised)s;
    border: none;
    border-radius: %(radius_sm)dpx;
    padding: 6px;
}
QMenu::item { padding: 7px 22px 7px 14px; border-radius: %(radius_sm)dpx; color: %(fg)s; }
QMenu::item:selected { background: %(hover)s; }
QMenu::separator { height: 1px; background: %(div)s; margin: 4px 8px; }
QToolTip {
    background: %(raised)s;
    color: %(fg)s;
    border: none;
    border-radius: %(radius_sm)dpx;
    padding: 6px 10px;
}

/* ===== 列表行（自绘，替代 Tk 的 Treeview）===== */
QFrame#ListRow { background: transparent; border: none; border-radius: %(radius_sm)dpx; }
QFrame#ListRow[hovered="true"] { background: %(hover)s; }
QFrame#ListRow[selected="true"] { background: %(accent_muted)s; }

/* ===== 胶囊 ===== */
QLabel#Pill {
    background: %(hover)s;
    color: %(dim)s;
    border-radius: %(radius_pill)dpx;
    padding: 2px 9px;
    font-size: %(fs_tiny)dpx;
}
QLabel#PillOn {
    background: %(accent_muted)s;
    color: %(accent_text)s;
    border-radius: %(radius_pill)dpx;
    padding: 2px 9px;
    font-size: %(fs_tiny)dpx;
}
""" % {
        "ff": ff,
        "ff_mono": ff_mono,
        "fg": fg,
        "dim": dim,
        "faint": faint,
        "bg": bg,
        "bg_deep": T.BG_DEEP,
        "raised": raised,
        "hover": hover,
        "input": T.BG_INPUT,
        "input_focus": T.BG_DEEP,
        "bg_pressed": T.BG_DEEP,
        "accent": accent,
        "accent_hover": accent_hover,
        "accent_pressed": accent_pressed,
        "accent_text": T.ACCENT_TEXT,
        "accent_muted": T.ACCENT_MUTED,
        "on_accent": on_accent,
        "fg_disabled": T.FG_DISABLED,
        "div": div,
        "radius": radius,
        "radius_sm": T.RADIUS_SM,
        "radius_pill": T.RADIUS_PILL,
        "fs_body": T.FS_BODY,
        "fs_title": T.FS_TITLE,
        "fs_heading": T.FS_HEADING,
        "fs_small": T.FS_SMALL,
        "fs_tiny": T.FS_TINY,
        "scroll_thumb": T.BG_HOVER,
        "scroll_thumb_hover": T.FG_TERTIARY,
    }


def apply_theme(app):
    """一次性应用字体 + 调色板 + QSS，返回实际使用的字体族名。

    调用点必须在 QApplication 创建之后、任何窗口创建之前。
    """
    family = apply_app_font(app)
    apply_palette(app)
    app.setStyleSheet(build_qss(family))
    return family
