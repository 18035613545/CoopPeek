# -*- coding: utf-8 -*-
"""共享端引擎层：客户端连接态、frpc 生命周期、运行时状态与 TCP 服务端。"""

from cooppeek.host.client import ClientInfo, client_sender_loop
from cooppeek.host.frp import FrpManager, sanitize_secret
from cooppeek.host.runtime import UNSET, HostRuntime
from cooppeek.host.server import (
    bind_listener,
    handle_client,
    listen_target,
    route_frame,
    run_server,
)

__all__ = [
    "ClientInfo",
    "FrpManager",
    "HostRuntime",
    "UNSET",
    "bind_listener",
    "client_sender_loop",
    "handle_client",
    "listen_target",
    "route_frame",
    "run_server",
    "sanitize_secret",
]
