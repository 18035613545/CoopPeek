# -*- coding: utf-8 -*-
"""观看端引擎与 UI 层之间的窄端口协议（彻底解耦，无 Tk 旧名回退）。"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

#: 登录/注册对话框结果：(mode="login"|"register", username, password)
CredResult = tuple[str, str, str]


@runtime_checkable
class ViewerPort(Protocol):
    """Channel 对宿主控制器/UI 层的全部依赖面。"""

    cfg: dict[str, Any]
    mainloop_ready: threading.Event

    def post_ui(self, fn: Callable[[], None]) -> None: ...

    def enqueue_cred_request(
        self,
        channel: Any,
        done: threading.Event,
        box: dict[str, Any],
    ) -> None: ...

    def notify_frame(self, channel: Any) -> None: ...

    def notify_status(self, channel: Any) -> None: ...

    def notify_room_changed(self, channel: Any) -> None: ...

    def show_panel_status(self, msg: str, error: bool = False) -> None: ...

    def ask_share_invite(self, channel: Any, requester: str) -> None: ...

    def save_channels(self) -> None: ...
