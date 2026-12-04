# -*- coding: utf-8 -*-
"""观看端无头引擎层：UI 端口协议、频道网络/解码状态机、全局热键与业务控制器。"""

from cooppeek.viewer.channel import Channel, ChannelSnapshot
from cooppeek.viewer.controller import (
    ALPHA_MAX,
    ALPHA_MIN,
    LAYOUT_PRESETS,
    WIDTH_MAX,
    WIDTH_MIN,
    ViewerController,
    compute_panel_geometry,
    fit_display_width,
)
from cooppeek.viewer.hotkeys import HotkeyManager
from cooppeek.viewer.port import CredResult, ViewerPort

__all__ = [
    "ALPHA_MAX",
    "ALPHA_MIN",
    "Channel",
    "ChannelSnapshot",
    "CredResult",
    "HotkeyManager",
    "LAYOUT_PRESETS",
    "ViewerController",
    "ViewerPort",
    "WIDTH_MAX",
    "WIDTH_MIN",
    "compute_panel_geometry",
    "fit_display_width",
]
