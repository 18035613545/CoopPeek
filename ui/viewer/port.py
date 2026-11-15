# -*- coding: utf-8 -*-
"""观看端 UI 端口：`Channel` 与 UI 层之间**唯一**的接触面。

为什么需要这一层
----------------
`Channel`（52 个方法、约 2000 行）是纯业务对象：握手、鉴权、解码、共享。
但它有 7 处必须"叫醒"界面（弹登录框、状态栏报错、刷新源列表、请求共享确认…）。
旧实现让 `Channel` 直接持有 `ViewerApp` 并调它的私有方法（`owner._post_ui`、
`owner._panel_set_status`、`owner._cred_requests`、`owner.root`），于是：

- 业务对象知道 UI 的内部结构（队列、控件、Tk root），换框架就得改业务代码；
- 想单测 `Channel` 就得造一个假 `ViewerApp`，测试被迫依赖 UI 形状。

本模块把这 7 个点收成一个窄协议。`Channel` 只认这套接口，`ViewerApp` 负责实现。
换 UI 框架时**只改实现方**，`Channel` 一行不动——这是本轮"UI 全部搬入 ui/"
能安全落地的前提。

线程约束
--------
`Channel` 的接收线程会调用这些方法，因此**实现方必须保证线程安全**：
- `post_ui(fn)`：只入队，由主线程排空（绝不能在调用线程里碰控件）。
- 其余方法（`panel_set_status` / `on_peers_changed` / `ask_share_invite`）
  通过 `post_ui` 间接转到主线程，不直接在接收线程里执行。
"""
from __future__ import annotations

import queue
import threading


class ViewerPort:
    """`Channel` 需要的全部 UI 能力。默认实现是"无界面"空壳（用于命令行/测试）。

    刻意做成**具体类而非 Protocol**：`Channel` 会拿它当默认值用，抽象基类没法直接
    实例化，而 `ViewerPort()` 作为"没有界面时也要能跑"的兜底是真实需求
    （`test_item9_source_reject.py` 等直接在无界面下跑 `Channel`）。
    """

    def __init__(self, cfg=None):
        #: 配置（`Channel` 读 `owner.cfg["viewer"]`）
        self.cfg = cfg if isinstance(cfg, dict) else {"viewer": {}}
        #: 登录请求队列：(channel, done_event, box) 三元组，由主线程弹框
        self.cred_requests = queue.Queue()
        #: 主循环就绪信号（`Channel` 等它置位后才连接，避免向导期间抢跑）
        self.mainloop_ready = threading.Event()
        #: UI 回调队列：工作线程只入队，主线程排空
        self.ui_queue = queue.SimpleQueue()

    # ------------------------- 线程调度 -------------------------

    def post_ui(self, fn):
        """把一个回调排到主线程执行。**只入队，不执行**。

        第 108 条（B14）：旧实现直接 `root.after(0, fn)`，`running` 判断与调用之间
        有窗口——退出后 Tcl 解释器已销毁，仍可能被投递命令（解释器层崩溃，
        `except` 兜不住）。只入队保证"投递"永远安全。
        """
        try:
            self.ui_queue.put(fn)
        except Exception:
            pass

    def drain_ui(self, limit=64):
        """主线程排空回调队列，返回执行条数。单条异常不打断后续。"""
        done = 0
        while done < limit:
            try:
                fn = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            except Exception:
                break
            try:
                fn()
            except Exception:
                import logging
                logging.getLogger(__name__).warning("UI 回调执行失败", exc_info=True)
            done += 1
        return done

    # ------------------------- 界面动作（实现方可覆盖） -------------------------

    def panel_set_status(self, text, error=False):
        """在面板状态栏写一行（错误时用错误色）。无界面时什么都不做。"""

    def on_peers_changed(self):
        """peer 列表变了，需要刷新"画面源"。无界面时什么都不做。"""

    def ask_share_invite(self, channel, requester):
        """有人请求共享画面，需要本机确认（v2.0 §P2：必须非模态）。"""

    def save_channels(self):
        """频道列表变更后落盘。"""
