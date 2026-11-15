# -*- coding: utf-8 -*-
"""观看端应用外壳：把悬浮窗、控制台、对话框装配起来并驱动主循环。

这里放什么、不放什么
--------------------
**放**：窗口创建与布局、Qt 定时器（poll / 去抖落盘）、把业务状态喂给视图、
     对话框的弹出与结果回填、热键线程的启动与收尾。
**不放**：任何协议 / 编解码 / 网络时序 / 鉴权 / 配置语义。那些在 `viewer.Channel`
     与 `common` 里，本模块只调用它们。

为什么不是"把 ViewerApp 整个搬过来"
-----------------------------------
`viewer.py` 里 `ViewerApp` 的 98 个方法中，约一半是纯业务（频道增删、配置写回、
共享会话巡检、退出编排），另一半才是 UI。整类搬走会让 `Channel` 反过来依赖
`ui` 包，形成"业务→UI→业务"的环。因此拆分口径是：

- `viewer.ViewerApp`：**保留**全部业务方法名与语义（测试按名绑定，也是职责所在），
  其中原本直接碰 Tk 控件的语句改为调用本模块暴露的窗口对象。
- `ui.viewer.app.ViewerWindows`：只管"窗口与控件"，不认识 `Channel`。

这样 `viewer` → `ui` 是单向依赖，`Channel` 只认 `ui.viewer.port.ViewerPort`。

线程约束
--------
Qt 的控件只能在主线程操作。本模块所有公开方法都假定在主线程被调用；
工作线程一律经 `ViewerPort.post_ui` 入队，由 `poll()` 在主线程排空。
"""
import logging

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

import ui.dialogs as D
from ui.viewer.overlay import OverlayWindow
from ui.viewer.panel import PanelWindow

log = logging.getLogger(__name__)

#: 轮询间隔（毫秒）。与 Tk 版 `root.after(15, self.poll)` 一致。
POLL_MS = 15
#: 配置去抖落盘间隔（第 64 条：拖动滑块时合并写盘）
SAVE_DEBOUNCE_MS = 500


def ensure_app(argv=None):
    """确保存在唯一的 QApplication 并应用主题，返回它。

    Qt 只允许一个 QApplication 实例，重复创建会让进程直接崩（且崩在 C++ 层，
    Python 侧看不到 traceback）。因此这里统一走 `instance()` 探测。
    """
    import ui.theme as theme

    app = QApplication.instance()
    if app is None:
        app = QApplication(argv or ["cooppeek-viewer"])
    theme.apply_theme(app)
    return app


class ViewerWindows(QObject):
    """观看端窗口集合：悬浮窗 + 控制台面板 + 对话框宿主。

    信号（供 `viewer.ViewerApp` 连接，命名对齐旧面板回调）：
    - `channel_activated(int)` / `channel_add_requested()` / `channel_remove_requested(int)`
    - `share_toggled()` / `source_activated(str)` / `member_share_requested(str)`
    - `layout_preset_clicked(str)` / `width_changed(int)` / `alpha_changed(float)`
    - `click_through_toggled(bool)` / `topmost_toggled(bool)`
    - `background_pick_requested()` / `diagnostics_requested()` / `about_requested()`
    - `quit_requested()`
    """

    channel_activated = Signal(int)
    channel_add_requested = Signal()
    channel_remove_requested = Signal(int)
    share_toggled = Signal()
    source_activated = Signal(str)
    member_share_requested = Signal(str)
    layout_preset_clicked = Signal(str)
    width_changed = Signal(int)
    alpha_changed = Signal(float)
    click_through_toggled = Signal(bool)
    topmost_toggled = Signal(bool)
    background_pick_requested = Signal()
    diagnostics_requested = Signal()
    about_requested = Signal()
    quit_requested = Signal()

    def __init__(self, title="", display_width=480, alpha=0.9,
                 click_through=True, panel_topmost=True, background_image=""):
        super().__init__()
        self.overlay = OverlayWindow(title)
        self.overlay.set_display_width(display_width)
        self.overlay.set_alpha(alpha)
        self.overlay.set_click_through(click_through)

        self.panel = PanelWindow()
        self.panel.setWindowTitle(title)
        self.panel.set_topmost(panel_topmost)
        if background_image:
            try:
                self.panel.apply_background_image(background_image)
            except Exception:
                log.info("面板背景图应用失败，使用纯色", exc_info=True)

        self._wire()

    def _wire(self):
        """把面板信号原样转发出去（本类不做业务决策，只做接线）。"""
        p = self.panel
        p.channel_activated.connect(self.channel_activated)
        p.channel_add_requested.connect(self.channel_add_requested)
        p.channel_remove_requested.connect(self.channel_remove_requested)
        p.share_toggled.connect(self.share_toggled)
        p.source_activated.connect(self.source_activated)
        p.member_share_requested.connect(self.member_share_requested)
        p.layout_preset_clicked.connect(self.layout_preset_clicked)
        p.width_changed.connect(self.width_changed)
        p.alpha_changed.connect(self.alpha_changed)
        p.click_through_toggled.connect(self.click_through_toggled)
        p.topmost_toggled.connect(self.topmost_toggled)
        p.background_pick_requested.connect(self.background_pick_requested)
        p.diagnostics_requested.connect(self.diagnostics_requested)
        p.about_requested.connect(self.about_requested)
        p.quit_requested.connect(self.quit_requested)

    # ------------------------- 显示 -------------------------

    def show(self):
        """先显示悬浮窗，再显示面板。

        顺序有讲究：`_position_top_right` 依赖悬浮窗已完成布局（拿到真实尺寸），
        面板的"让位定位"又要读悬浮窗位置。反序会让面板先占位、悬浮窗再贴边，
        两者叠在一起（旧版 `_panel_layout` 的 ④ 就是为此存在）。
        """
        self.overlay.show()
        self.overlay.position_top_right()
        self.panel.show()
        self.panel.position_left_of(self.overlay)

    def close(self):
        for w in (self.panel, self.overlay):
            try:
                w.close()
            except Exception:
                log.debug("关闭窗口失败", exc_info=True)


class Poller(QObject):
    """主线程定时器：驱动业务轮询与去抖落盘。

    两个定时器分开而不是共用一个：
    - `poll` 要 15ms 一次（贴图实时性），
    - 落盘去抖要 500ms（第 64 条，拖动滑块时合并写盘）。
    合并成一个会让落盘频率跟着 poll 走，写盘次数放大 30 倍。
    """

    tick = Signal()
    save_due = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._poll = QTimer(self)
        self._poll.setInterval(POLL_MS)
        self._poll.timeout.connect(self.tick)

        self._save = QTimer(self)
        self._save.setSingleShot(True)
        self._save.setInterval(SAVE_DEBOUNCE_MS)
        self._save.timeout.connect(self.save_due)

    def start(self):
        self._poll.start()

    def stop(self):
        self._poll.stop()

    def running(self):
        return self._poll.isActive()

    def set_idle_interval(self, ms):
        """poll 空闲退避：画面静止时把 15ms 放宽到 33/50ms（A4 §3.2）。

        只在 `receiving` 且无新帧时调用；有新帧或状态变化时必须回到 POLL_MS。
        """
        ms = max(POLL_MS, int(ms))
        if self._poll.interval() != ms:
            self._poll.setInterval(ms)

    def schedule_save(self):
        """重置去抖定时器（每次改动都往后推 500ms，停手后才落盘）。"""
        self._save.start()

    def cancel_save(self):
        self._save.stop()

    def save_pending(self):
        return self._save.isActive()

    def flush_save_now(self):
        """立即落盘（退出兜底 / 去抖到期）。"""
        self._save.stop()
        self.save_due.emit()


def make_dialogs():
    """对话框工厂。集中在一处，便于把"非模态"这类硬约束写死（v2.0 §P2）。"""
    return D
