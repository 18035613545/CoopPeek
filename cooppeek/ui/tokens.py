# -*- coding: utf-8 -*-
"""设计令牌：KOOK/Discord 精修暗色层级、WCAG 对比度锁、间距与字号体系。"""

from __future__ import annotations

import re

# ------------------------------- 背景层级 -------------------------------
# 三层递进明度建立明确的空间纵深：最左频道轨 -> 中间成员栏 -> 主内容舞台 -> 悬浮卡片。
BG_DEEP = "#0C0D12"      # 最底层 / 左侧频道图标轨
BG_SIDEBAR = "#11131A"   # 中间小队与频道侧栏
BG_BASE = "#161821"      # 主内容舞台基底
BG_RAISED = "#1D202B"    # 卡片 / 区块容器
BG_HOVER = "#262A38"     # 悬停 / 次级交互态
BG_ACTIVE = "#2E3345"    # 按下 / 激活态
BG_INPUT = "#0E1017"     # 输入框凹陷底色

# ------------------------------- 边框与分隔 -------------------------------
BORDER_SUBTLE = "#252938"         # 装饰性容器边框（卡片、面板、浮窗外框）
BORDER_INPUT = "#6B738C"          # 输入框、复选框、滑块槽、滚动条与未开启开关轨道（>= 3.0:1）
BORDER_CONTROL = "#6B738C"        # 交互按钮、胶囊按钮、频道图标与标签页边框（>= 3.0:1）
BORDER_CONTROL_HOVER = "#757D99"  # 交互控件悬停边框（对 BG_ACTIVE 亦 >= 3.0:1）
BORDER_FOCUS = "#7C6AF2"
DIVIDER = "#202430"

# ------------------------------- 焦点指示器（WCAG 2.2 SC 2.4.7 / 1.4.11） -------------------------------
# 焦点环统一由令牌驱动：暗色表面用 BORDER_FOCUS（3.54:1~4.81:1），实心强调/危险按钮用白边（>= 4.87:1）。
FOCUS_RING_WIDTH = 2
FOCUS_RING_OFFSET = 2
FOCUS_RING_COLOR = BORDER_FOCUS
FOCUS_RING_ON_FILL = "#FFFFFF"
FOCUS_CONTRAST_MIN = 3.0

# ------------------------------- 文字层级 -------------------------------
FG_PRIMARY = "#F0F2F8"    # 正文主色（>= 12:1）
FG_SECONDARY = "#A6ACBE"  # 次要说明（>= 5.5:1）
FG_TERTIARY = "#8B92A7"   # 弱化辅助（>= 4.5:1）
FG_DISABLED = "#4B5063"   # 禁用态

# ------------------------------- 强调色 -------------------------------
# 保持 KOOK/Discord 克制感：全屏只用极少数主填充按钮，其余采用柔和底色或边框按钮。
ACCENT = "#6B5CE7"           # 主按钮填充（白字对比度 >= 4.9:1）
ACCENT_HOVER = "#5E4FD4"     # 悬停变深以保证白字对比度持续提升
ACCENT_PRESSED = "#5143BE"   # 按下更深
ACCENT_TEXT = "#9B8FFA"      # 前景强调（链接、选中态、图标 >= 5.5:1）
ACCENT_MUTED = "#262246"     # 选中行柔和紫底
FG_ON_ACCENT = "#FFFFFF"

# ------------------------------- 状态色 -------------------------------
# 状态圆点与徽章对比度严格落在 [4.0, 7.5]，既清晰可辨又不抢正文视觉权重。
STATUS_ONLINE = "#4DA87A"
STATUS_BUSY = "#C49535"
STATUS_ERROR = "#D96A6A"
STATUS_OFFLINE = "#80869B"

# 柔和语义底色（用于徽章与内联提示条）
TONE_ONLINE_BG = "#162C24"
TONE_BUSY_BG = "#2D2514"
TONE_ERROR_BG = "#321B20"
TONE_NEUTRAL_BG = "#232736"

# ------------------------------- 危险操作色 -------------------------------
DANGER = "#B8424A"
DANGER_HOVER = "#A3373F"
DANGER_PRESSED = "#8F2D35"

# ------------------------------- 圆角 -------------------------------
RADIUS_XS = 4
RADIUS_SM = 6
RADIUS_MD = 10
RADIUS_LG = 14
RADIUS_PILL = 999

# ------------------------------- 间距（4px 基准） -------------------------------
SP_XS = 4
SP_S = 8
SP_M = 12
SP_L = 16
SP_XL = 24
SP_2XL = 32

# ------------------------------- 字号阶梯 -------------------------------
FS_DISPLAY = 18
FS_TITLE = 15
FS_HEADING = 13
FS_BODY = 12
FS_SMALL = 11
FS_TINY = 10

FONT_FAMILIES: tuple[str, ...] = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "微软雅黑",
    "Segoe UI",
    "SimHei",
)

FONT_MONO_FAMILIES: tuple[str, ...] = (
    "Cascadia Mono",
    "Consolas",
    "Courier New",
)

# ------------------------------- 布局尺寸 -------------------------------
ICON_RAIL_W = 60
SIDEBAR_W = 244
SIDEBAR_W_COMPACT = 184
VIEWER_PANEL_MIN_W = 640
VIEWER_PANEL_MIN_H = 420
VIEWER_COMPACT_BREAKPOINT = 780
HOST_SIDEBAR_W = 184
MAX_CONTENT_W = 760
ROW_H = 34
ROW_H_COMPACT = 28
MIN_TARGET_SIZE = 24  # WCAG 2.2 SC 2.5.8 最小指针目标尺寸（逻辑像素）
STATUS_DOT = 7
LOG_LINES = 8

# ------------------------------- 对比度校验 -------------------------------
_HEX_RE = re.compile(r"^#([0-9a-fA-F]{6})$")


def parse_hex(color: str) -> tuple[int, int, int]:
    """把 `#RRGGBB` 解析为 (r, g, b)；非法格式抛 ValueError。"""
    m = _HEX_RE.match(color)
    if not m:
        raise ValueError("颜色必须形如 #RRGGBB：%r" % (color,))
    v = m.group(1)
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def relative_luminance(color: str) -> float:
    """WCAG 相对亮度（0~1）。"""
    r, g, b = parse_hex(color)

    def _channel(c: int) -> float:
        norm = c / 255.0
        return norm / 12.92 if norm <= 0.03928 else ((norm + 0.055) / 1.055) ** 2.4

    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def ui_contrast_ratio(fg: str, bg: str) -> float:
    """计算两色的 WCAG 对比度（1.0~21.0）。"""
    a, b = relative_luminance(fg), relative_luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def rgba(color: str, alpha: float) -> str:
    """把 `#RRGGBB` 与不透明度转为 Qt QSS 的 `rgba(r, g, b, a)`。"""
    if not 0.0 <= alpha <= 1.0:
        raise ValueError("alpha 必须在 0~1：%r" % (alpha,))
    r, g, b = parse_hex(color)
    return "rgba(%d, %d, %d, %s)" % (r, g, b, round(alpha, 3))


#: 前景色对常用卡片底色 CONTRAST_BG 的最低对比度（由 tests/ui/test_tokens.py 锁定）
CONTRAST_REQUIREMENTS: dict[str, float] = {
    "FG_PRIMARY": 12.0,
    "FG_SECONDARY": 5.5,
    "FG_TERTIARY": 4.5,
    "ACCENT_TEXT": 4.5,
}

#: 状态色对比度上下界（既可辨又不喧宾夺主）
STATUS_CONTRAST_RANGE: tuple[float, float] = (4.0, 7.5)

#: 前景与状态色默认校验背景（卡片承载面）
CONTRAST_BG = BG_RAISED

#: 交互控件边界与图形部件对相邻表面的最低对比度（WCAG 2.2 SC 1.4.11，由 tests/ui/test_tokens.py 锁定）
NON_TEXT_CONTRAST_REQUIREMENTS: dict[str, tuple[tuple[str, ...], float]] = {
    "BORDER_INPUT": (
        ("BG_DEEP", "BG_BASE", "BG_RAISED", "BG_INPUT", "BG_HOVER", "FG_ON_ACCENT"),
        3.0,
    ),
    "BORDER_CONTROL": (
        ("BG_DEEP", "BG_BASE", "BG_RAISED", "BG_INPUT", "BG_HOVER", "FG_ON_ACCENT"),
        3.0,
    ),
    "BORDER_CONTROL_HOVER": (
        ("BG_DEEP", "BG_BASE", "BG_RAISED", "BG_INPUT", "BG_HOVER", "BG_ACTIVE", "FG_ON_ACCENT"),
        3.0,
    ),
    "BORDER_FOCUS": (
        ("BG_DEEP", "BG_BASE", "BG_RAISED", "BG_INPUT", "BG_HOVER", "BG_ACTIVE", "FG_ON_ACCENT"),
        3.0,
    ),
}
