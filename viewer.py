# -*- coding: utf-8 -*-
"""联机画面观看端：TCP 客户端接收解码 + 屏幕右上角置顶悬浮窗（多频道）。

每个画面来源对应一个 Channel 实例，各自独立连接、接收与重连；
悬浮窗只显示当前活动频道（self.active_idx）的最新帧。

依赖：opencv-python、numpy、Pillow、pywin32。
"""

import argparse
import base64
import ctypes
import ctypes.wintypes
import json
import math
import os
import queue
import secrets
import socket
import struct
import sys
import threading
import time
from collections import deque

import win32con
import win32gui

# A3（第 133 条）：重依赖改为 main() 里极简 splash 上屏后由 _load_heavy() 加载。
# onedir 冷启动时 cv2.pyd（~86MB）是导入大头；win32*/tkinter 是 Tk 系最轻的
# 依赖，保留顶层。cv2/np/Image/ImageTk/share_mod 的全部使用点都在函数体内
# （模块导入期零引用），哨兵初值不会被触及。
cv2 = np = Image = ImageTk = share_mod = codec_mod = None


def _load_heavy():
    """惰性加载重依赖（幂等）：cv2 / numpy / PIL / share→pipeline 链 / codec→av。

    G27/ui-039（2026-09-24）：`import codec as codec_mod` 曾在模块顶层，而 codec.py
    顶层 `import av`——onedir 下 FFmpeg 全部 DLL 仍记在 splash 出现之前，第 133 条
    "重依赖延后"的收益被吃掉一半。现在与 cv2/PIL 同批延后到 splash 之后。
    """
    global cv2, np, Image, ImageTk, share_mod, codec_mod
    if cv2 is not None:
        return
    import cv2 as _cv2
    import numpy as _np
    from PIL import Image as _Image
    from PIL import ImageTk as _ImageTk

    import codec as _codec
    import share as _share
    cv2, np, Image, ImageTk = _cv2, _np, _Image, _ImageTk
    share_mod, codec_mod = _share, _codec

class _MessageBox:
    """`tkinter.messagebox` 的同名方法替身（`parent=` 参数照旧接受）。

    v2.1：Tk 的 messagebox 在 Qt 进程里会另起一个 Tcl 解释器（没有 `tk.Tk()` 时
    直接抛 `RuntimeError: Too early to create dialog window`），而本文件里六处
    提示框都落在异常路径（导出失败、配置写盘失败…）——最需要看见信息时反而炸掉。

    保留模块级名字 `messagebox` 是刻意的：`tests/test_bugfix_20260920_dist014.py`
    用 `mock.patch.object(viewer, "messagebox")` 拦截弹窗，改名会让它失效。
    `parent=` 用 Qt 语义（有则作为父窗，None 则独立窗口）。
    """

    def showinfo(self, title, message, parent=None, **_kw):
        self._run("information", title, message, parent)

    def showwarning(self, title, message, parent=None, **_kw):
        self._run("warning", title, message, parent)

    def showerror(self, title, message, parent=None, **_kw):
        self._run("critical", title, message, parent)

    def askyesno(self, title, message, parent=None, **_kw):
        """返回 bool（Tk 口径）。建不出 QApplication 时按"否"处理。"""
        try:
            from PySide6.QtWidgets import QMessageBox

            from ui.viewer.app import ensure_app

            ensure_app(["cooppeek-viewer"])
            ret = QMessageBox.question(
                parent, str(title), str(message),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            return ret == QMessageBox.StandardButton.Yes
        except Exception:
            log.warning("确认框无法显示，按「否」处理：%s", title, exc_info=True)
            return False

    @staticmethod
    def _run(kind, title, message, parent):
        """弹一个单按钮提示框。

        失败只记日志：这些调用点几乎全在异常处理路径上，提示框再抛异常会把
        真正的错误盖掉（旧实现在没有 Tk 解释器时正是如此）。
        """
        try:
            from PySide6.QtWidgets import QMessageBox

            from ui.viewer.app import ensure_app

            ensure_app(["cooppeek-viewer"])
            fn = {
                "information": QMessageBox.information,
                "warning": QMessageBox.warning,
                "critical": QMessageBox.critical,
            }[kind]
            fn(parent, str(title), str(message))
        except Exception:
            log.warning("提示框无法显示（%s）：%s", kind, title, exc_info=True)


#: `tkinter.messagebox` 的 Qt 替身（原名保留，见 `_MessageBox` 的 docstring）
messagebox = _MessageBox()

import diag
import invite
import logger
import ui_common
import update_check
from common import (
    APP_COPYRIGHT,
    APP_NAME,
    APP_VERSION,
    CODEC_H264,
    # v2.1 订正：迁移时曾把 CODEC_HEVC 当"UI 专用常量"删掉（当年它只用于给 Treeview
    # 拼 "HEVC·" 前缀）。它其实是**协议常量**，`ui/viewer/panel.py` 的 set_channels
    # 自己会判编码类型；viewer 侧仍要保留这个名字——多份测试按 `viewer.CODEC_HEVC`
    # 造源切换场景（故意设成非 H264，验证提交/回滚都复位为 H264）。
    # ruff 认为"导入了没用"，因此在模块末尾的 __all__ 里显式列出它的对外身份。
    CODEC_HEVC,
    KDF_SALT_HEX_LEN,
    MSG_FRAME,
    MSG_VIDEO,
    # D1（实现方案 §10）：挑战-应答认证公共件（口令不再过网）
    PBKDF2_ITERATIONS,
    # auth-002/auth-003（2026-09-18，协议 v2.3）：proof 绑定用户名；仅与支持该版本的
    # 共享端走挑战-应答（旧版明确拒绝，不再降级明文口令）
    PROTO_CHAL_MIN_MINOR,
    # C2 §7 第 3 步：认证期 CTRL 随带协议版本
    PROTOCOL_VERSION,
    VIDEO_FLAG_KEY,
    # net-045（2026-10-09）：视频帧载荷带单调递增序号的协议次版本门槛（v2.4）
    VIDEO_SEQ_MINOR,
    # C2（实现方案 §7）：action 常量表单点来源
    Act,
    # auth-002（2026-09-18）：挑战参数校验（salt 形态/长度）
    _is_hex_str,
    app_dirs,
    b64d,
    b64e,
    challenge_mac,
    client_handshake,
    data_dir,
    derive_dk,
    enable_dpi_awareness,
    exe_dir,
    load_config,
    message_pump,
    parse_addr,
    # net-051（v2.5）：质量反馈的字段口径与解析（两端共用同一份定义）
    parse_feedback,
    # v2.0 · P1（小队房间）：房间成员与房间名的解析口径（两端共用同一份定义）
    parse_room_members,
    parse_video_auto,
    recv_msg,
    room_name_of,
    # C1（优化方案 2026-09-17）：原 _cfg_int/_cfg_float 私有副本并入 common。
    safe_float,
    safe_int,
    save_config,
    send_msg,
    tune_socket,
)

#: 模块级日志（logger.setup_logger(cfg) 幂等初始化后生效）
log = logger.get_logger()

#: v2.1：`viewer` 对外承诺的协议常量。
#:
#: `CODEC_HEVC` 在本模块内已无直接使用（编码类型的展示搬进了
#: `ui/viewer/panel.py`），但它是**协议层对外契约**的一部分：多份测试按
#: `viewer.CODEC_HEVC` 构造"故意非 H264"的源切换场景。显式列出，既让 ruff
#: 明白这是有意的重导出，也让下一个读代码的人知道不能顺手删。
__all__ = ["CODEC_HEVC", "ViewerApp", "Channel", "main"]

#: T-16（2026-09-24）：延迟样本环上限。测试必须引用本常量而不是自造 900——
#: 旧用例自己建 deque(maxlen=900)，把生产值改成 90000 仍会绿（假绿）。
_LATENCY_RING_MAX = 900

#: R8-UI-02（2026-10-10）：视频帧序号缺口的告警阈值。取 8 ≈ 一个 GOP 量级
#: （默认 GOP 30 帧，但 8 帧的丢包已足够让参考链明显断裂），低于它对网络抖动
#: 告警没有意义，高于它则用户已经在花屏了才留痕。
_GAP_WARN_THRESHOLD = 8

#: net-051（v2.5）：悬浮窗状态行里"积压"的显示门槛（毫秒）。
#: 比共享端判"卡"的门槛（common.FB_STUCK_BACKLOG_MS=800）低——这一行是给**本机
#: 用户**看的，早点看见"开始排队了"比等到已经卡住才知道有用。
_FB_DISPLAY_BACKLOG_MS = 200.0
#: 丢帧率的显示门槛（百分比）：低于 1% 是正常网络抖动，不必占状态行的位置。
_FB_DISPLAY_DROP_PCT = 1.0

#: 品牌标题（面板标题/悬浮窗占位文字共用）
APP_TITLE = "%s v%s" % (APP_NAME, APP_VERSION)

#: 模块级 Tk 根窗口引用，供未捕获异常处理定位父窗口
_TK_ROOT = None


# 第 136 条（C3）：兜底钩子实现收拢至 ui_common.install_excepthooks（第 79/100/15 条
# 语义并集）。sys.excepthook 的**安装**仍延迟到 main()，不在 import 时无条件执行：
# 否则任何 import viewer 的进程（含单元测试套件）都会被全局换成会弹**模态**
# messagebox 的钩子；测试期间一旦有异常逃逸到解释器顶层，整套件就卡在 GUI 对话框后面。

#: 全局热键修饰键
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000  # Win7+：按住不连发，避免长按瞬间扫过全部频道
#: 按键
VK_X = 0x58
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_1 = 0x31
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
#: 各热键独立 ID：1=Ctrl+Alt+X 切换穿透，2=Ctrl+Alt+← 上一个频道，3=Ctrl+Alt+→ 下一个频道，
#: 4=Ctrl+Alt+↑ 上一个画面源，5=Ctrl+Alt+↓ 下一个画面源
HOTKEY_ID_TOGGLE = 1
HOTKEY_ID_PREV = 2
HOTKEY_ID_NEXT = 3
HOTKEY_ID_SRC_PREV = 4
HOTKEY_ID_SRC_NEXT = 5
HOTKEY_ID_DIRECT_BASE = 10  # Alt+1..9 直达频道：ID = 10..18
HOTKEY_DEFS = [
    (HOTKEY_ID_TOGGLE, VK_X),
    (HOTKEY_ID_PREV, VK_LEFT),
    (HOTKEY_ID_NEXT, VK_RIGHT),
    (HOTKEY_ID_SRC_PREV, VK_UP),
    (HOTKEY_ID_SRC_NEXT, VK_DOWN),
]

#: 热键 ID → 可读名称（注册失败时精确告警用，item 41）
HOTKEY_NAMES = {
    HOTKEY_ID_TOGGLE: "Ctrl+Alt+X 切换穿透",
    HOTKEY_ID_PREV: "Ctrl+Alt+← 上一个频道",
    HOTKEY_ID_NEXT: "Ctrl+Alt+→ 下一个频道",
    HOTKEY_ID_SRC_PREV: "Ctrl+Alt+↑ 上一个画面源",
    HOTKEY_ID_SRC_NEXT: "Ctrl+Alt+↓ 下一个画面源",
}

#: 控制台面板深色主题配色（第 136 条 C3：色板单一来源在 ui_common，此处仅重导出）
#:
#: v2.1：BG/CARD/CTRL/DIM/FG 五项随最后几个 Tk 弹窗（关于/登录/向导/诊断）一起
#: 搬到 `ui.tokens`，本模块已无人引用。留下的是 `STATUS_COLOR` 真正用到的那几个。
#: 色值本身仍在 `ui_common`（`test_ui_common.py` 锁着 10 个值，跨框架不变）。
from ui_common import (  # noqa: E402
    COL_ACCENT,
    COL_CONNECTING,
    COL_OFFLINE,
    COL_ONLINE,
)

#: 频道状态 -> 中文文本 / 状态色
STATUS_TEXT = {
    "receiving": "在线",
    "connecting": "连接中",
    "disconnected": "断开",
    "auth": "需要登录",
}
STATUS_COLOR = {
    "receiving": COL_ONLINE,
    "connecting": COL_CONNECTING,
    "disconnected": COL_OFFLINE,
    "auth": COL_ACCENT,
}
#: 悬浮窗布局预设（第 9 轮）：(展示名, 目标宽度, 透明度)。宽度还会被屏幕余量夹紧
#: （见 fit_display_width），透明度不低于 ALPHA_MIN——Windows 上 alpha=0 的窗口等于
#: "消失且点不到"，手动滑块本来就限在 30%~100%，预设不能借一键操作绕过这条线。
#: standard 与 DEFAULT_CONFIG.viewer 的默认值同源（480 / 0.9），换"大宽屏"之后
#: 点「标准」即可回到出厂形态，不必再去拖两个滑块。
LAYOUT_PRESETS = {
    "wide":     ("大宽屏", 960, 1.0),
    "standard": ("标准",   480, 0.9),
    "minimap":  ("小地图", 320, 0.7),
}

#: 悬浮窗显示宽度下限（第 88 条：target_width=1 曾算出宽 0，观看端同族也不允许退到 0）
WIDTH_MIN = 160
WIDTH_MAX = 960
#: 透明度可调区间。下界 30% 不是审美选择：Windows 上 alpha=0 的置顶穿透窗既看不见
#: 也点不到，用户只能靠热键盲操作；上界 1.0 不设限制。
ALPHA_MIN = 0.30
ALPHA_MAX = 1.00
#: 悬浮窗贴边余量（px）：给"大宽屏"预设夹屏时从可用宽度里扣除，留出面板让位的缝
WIDTH_MARGIN = 400


def fit_display_width(screen_w, preferred, margin=WIDTH_MARGIN):
    """把想要的显示宽度夹到 [WIDTH_MIN, WIDTH_MAX] 且不超过屏幕可用宽度。

    screen_w 不可用（headless / 取屏失败 / 非数字）时不夹屏，只做区间夹紧；
    preferred 不可用时退回默认 480（与 DEFAULT_CONFIG.viewer.display_width 同值）。
    """
    try:
        want = int(preferred)
    except (TypeError, ValueError):
        want = 480
    want = max(WIDTH_MIN, min(WIDTH_MAX, want))
    try:
        room = int(screen_w) - int(margin)
    except (TypeError, ValueError):
        return want
    if room < WIDTH_MIN:
        return WIDTH_MIN
    return min(want, room)


def _qt():
    """惰性取 `ui.viewer.app` 模块（Qt 装配层）。

    为什么不写在模块顶层 import：`ui` 包会拉起 PySide6（约 132ms）以及 `ui.theme`
    的整套 QSS，而 `main()` 的第 133 条约定是"先上屏 splash，再加载重依赖"。
    放在函数里，`import viewer` 本身不碰 Qt——测试套件与 `--console` 路径因此
    完全不需要 Qt 装机就能导入本模块。
    """
    import ui.viewer.app as _app
    return _app


def _qt_timer(owner, ms, fn):
    """在 `owner`（QObject）上挂一个单次定时器，返回可取消的 QTimer。

    取代 Tk 的 `widget.after(ms, fn)`：Qt 必须持有 QTimer 引用，局部变量被回收
    时定时器会被 GC 连带取消（表现为"定时刷新只跑一次就停"），所以由调用方保存。
    """
    from PySide6.QtCore import QTimer
    t = QTimer(owner)
    t.setSingleShot(True)
    t.timeout.connect(lambda: _safe_call(fn))
    t.start(int(ms))
    return t


def _safe_call(fn):
    """执行 UI 回调并吞掉异常（记日志）。

    面板刷新链（第 91 条）与信号槽都要求"单次失败不能打断后续调度"。
    Qt 的信号槽在默认直连模式下，槽函数的异常会沿 emit() 抛回调用点——
    比 Tk 的 `after` 更容易把一次刷新失败放大成整条链路停摆，因此这里统一兜底。
    """
    try:
        fn()
    except Exception:
        log.warning("UI 回调执行失败", exc_info=True)


def _dpapi_encrypt(text):
    """用 Windows DPAPI 加密文本为 base64 字符串；不可用时返回 None（记录警告）。"""
    try:
        import win32crypt
        blob = win32crypt.CryptProtectData(text.encode("utf-8"), None, None, None, None, 0)
        return base64.b64encode(blob).decode("ascii")
    except Exception as e:
        log.warning("凭据加密不可用（DPAPI 不可用）：%s", e)
        return None


def _dpapi_decrypt(token):
    """解密 _dpapi_encrypt 产物；失败返回 None。"""
    if not token:
        return None
    try:
        import win32crypt
        blob = base64.b64decode(token.encode("ascii"))
        _, data = win32crypt.CryptUnprotectData(blob, None, None, None, 0)
        return data.decode("utf-8")
    except Exception:
        return None


# 第 94 条：回环地址别名，去重时折叠为同一规范主机，避免 localhost 与 127.0.0.1
# 被判为两个不同频道（进而同一用户在第二个频道触发"用户名已存在"→重复登录死循环）。
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def _has_real_attr(owner, name):
    """owner 上是否**真正定义**了 `name`（而不是被 Mock 自动造出来的）。

    为什么不能直接 `getattr(owner, name, None)` 判空
    ------------------------------------------------
    测试里有大量 `owner = mock.MagicMock()`。MagicMock 对**任意**属性名都会
    返回一个子 Mock（且 `callable()` 为真），于是"新名优先"会误判成"新名存在"，
    拿到一个与真实实现无关的 Mock，真实方法永远不会被调用——实测这条让
    `tests/test_v2_room.py` 两个用例从绿变红（`_ask_share_invite` 被调用 0 次）。

    判据改为：`name` 出现在实例 `__dict__` 里，**或**出现在类（及其 MRO）的
    `__dict__` 里。Mock 的自动属性两者都不满足，所以能被正确排除。
    """
    if name in getattr(owner, "__dict__", {}):
        return True
    cls = type(owner)
    return any(name in getattr(klass, "__dict__", {}) for klass in cls.__mro__)


def _pick(owner, new_name, old_name):
    """按"真实定义优先、新名优先"的顺序取一个可调用入口。"""
    if _has_real_attr(owner, new_name):
        fn = getattr(owner, new_name)
        if callable(fn):
            return fn
    return getattr(owner, old_name)


def _cred_queue_of(owner):
    """取 owner 上的登录请求队列。

    v2.1（UI 迁至 PySide6）：`Channel` 曾直接读 `owner._cred_requests`，等于让业务
    对象知道 UI 的内部结构。现在优先用端口契约名 `cred_requests`，同时保留旧名
    回退——测试里有大量"只用 `__new__` 造出来的假 owner"，它们只有旧名，
    强行改名会让这些测试全部红掉，而它们测的是别的东西（解码、选源、握手）。
    """
    if _has_real_attr(owner, "cred_requests"):
        q = owner.cred_requests
        if q is not None:
            return q
    return owner._cred_requests


def _post_ui_of(owner):
    """取 owner 的"投递到主线程"函数。

    同样是新名优先、旧名回退：端口叫 `post_ui`，旧实现叫 `_post_ui`。
    两者语义完全一致（只入队），因此回退不会改变时序。
    """
    return _pick(owner, "post_ui", "_post_ui")


def _ask_share_of(owner):
    """取 owner 的"请求共享画面确认"入口（新名 `ask_share_invite` / 旧名 `_ask_share_invite`）。"""
    return _pick(owner, "ask_share_invite", "_ask_share_invite")


def _panel_status_of(owner):
    """取 owner 的"面板状态栏写一行"入口（新名 `panel_set_status` / 旧名 `_panel_set_status`）。"""
    return _pick(owner, "panel_set_status", "_panel_set_status")


def _on_peers_changed_of(owner):
    """取 owner 的"peer 列表已变，刷新画面源"入口（新名 `on_peers_changed` / 旧名 `_on_peers_changed`）。"""
    return _pick(owner, "on_peers_changed", "_on_peers_changed")


def _save_channels_of(owner):
    """取 owner 的"频道列表落盘"入口（新名 `save_channels` / 旧名 `_save_channels`）。"""
    return _pick(owner, "save_channels", "_save_channels")


def _proto_minor_of(reply):
    """从一条回包里取共享端的协议次版本；返回 (字段可用?, 次版本或 None)。

    net-049（2026-10-24）：`_apply_probe_proto`（首次探测，全量落账）与
    `_refresh_host_proto`（连接期间的刷新，只更新不���空）共用这一份判据——
    两处各写一遍的话，改一处忘另一处，"能不能重新协商"与"协商到什么值"
    就会对不上（症状：共享端升级后观看端仍按旧次版本解帧，且日志看不出异常）。

    判据与 `_apply_probe_proto` 原实现**逐字一致**（R8-UI-01 口径）：
      · `proto` 必须是 list/tuple、长度 ≥ 2、主版本与本机相同；
      · 次版本必须是**真 int**（`bool` 排除——`isinstance(True, int)` 为真，
        漏判会把 `true` 当成次版本 1 而错开 v2.4 布局）；
      · float 次版本**不采信**（那是 JSON 里的畸形载荷，不是版本号）。

    区别只在"字段可用"的含义上：主版本不同 → 字段不可用（交给
    `proto_compatible` 口径处理），而不是"次版本未知"。
    """
    proto = reply.get("proto") if isinstance(reply, dict) else None
    valid = (isinstance(proto, list | tuple) and len(proto) >= 2
             and proto[0] == PROTOCOL_VERSION[0])
    if not valid:
        return False, None
    minor = proto[1]
    if isinstance(minor, int) and not isinstance(minor, bool):
        return True, minor
    return True, None


def _canonical_addr(addr):
    """把地址规范化为 (host_lower, port) 用于去重比较；非法地址抛 ValueError。

    第 94 条：复用 parse_addr 校验端口（非数字/越界/缺端口即抛 ValueError，由调用方在
    面板/向导显示原因），再按规范形去重——主机名小写、缺省端口补 5700、回环别名折叠为
    127.0.0.1。不做 DNS 解析：拼写错误等无法连通的主机名只能在连接期暴露，新增时不强校验。
    """
    host, port = parse_addr(addr)          # 非法端口/空地址在此抛 ValueError
    h = (host or "").strip().lower()
    if h in _LOOPBACK_HOSTS:
        h = "127.0.0.1"
    return h, port


def _viewer_hotkeys_cfg(cfg):
    """安全取 viewer.hotkeys 配置对象（B4，2026-09-11）。

    第 106 条（B16）已为 `viewer.channels` 做了同类规范化，`hotkeys` 漏了：手改成
    `"hotkeys": false` 时 `self.cfg["viewer"].get("hotkeys", {}).get("direct", True)`
    抛 AttributeError——在 `_build_panel` 里会让观看端**完全无法启动**（冒泡到 run()
    → main() 弹错误框后 sys.exit(1)），在 `_hotkey_loop` 里会让热键线程直接死亡且
    已注册的全局热键永不注销。这里统一兜底成 {} 并保留原默认语义。
    """
    viewer_cfg = cfg.get("viewer") if isinstance(cfg, dict) else None
    viewer_cfg = viewer_cfg if isinstance(viewer_cfg, dict) else {}
    hotkeys = viewer_cfg.get("hotkeys")
    if not isinstance(hotkeys, dict):
        if hotkeys is not None:
            log.warning("viewer.hotkeys 不是对象（%r），按默认值处理", hotkeys)
        return {}
    return hotkeys


def _normalize_channel_items(viewer_cfg):
    """把 config.viewer.channels 规范成非空的对象列表（第 106 条 / B16）。

    - 不是列表（手改成 "1.2.3.4:5700" / {}）→ 告警并忽略，回退默认频道；
    - 列表元素不是对象 → 跳过该元素；
    - 全部为空 → 用 server_addr 生成默认频道（向后兼容）。
    旧实现直接对元素调 .get()：字符串会被逐字符遍历、字典会遍历键，启动即崩。
    """
    viewer_cfg = viewer_cfg if isinstance(viewer_cfg, dict) else {}
    items = viewer_cfg.get("channels")
    if not isinstance(items, list):
        if items:
            log.warning("viewer.channels 不是列表（%r），已忽略并按默认频道处理", items)
        items = []
    out = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            log.warning("viewer.channels[%d] 不是对象（%r），已跳过", i, item)
            continue
        out.append(item)
    if not out:
        out = [{"name": "默认频道",
                "addr": viewer_cfg.get("server_addr", "127.0.0.1:5700")}]
    return out


class Channel:
    """单个画面来源：独立接收线程 + 最新帧缓存（BGR numpy 数组）。"""

    def __init__(self, name, addr, auth=None, owner=None, ephemeral=False):
        self.name = name
        self.addr = addr
        self.auth = auth or {}
        self.owner = owner
        # 第 100 条：命令行 --addr 临时加入的频道不写回 config.json（见 _save_channels）
        self.ephemeral = bool(ephemeral)
        self.username = (auth or {}).get("username", "")
        self.auth_msg = ""
        self._prompt_blocked_until = 0.0  # 取消登录后的冷却时刻，避免频繁重连狂弹对话框
        # 第 133 条（2026-09-11）：服务端最近一次拒绝原因与最近一次尝试的用户名——
        # 回填进登录框（红字提示 + 预填用户名），并在日志里明确写出"已弹出登录框"。
        # 原实现只有冷却和 auth_msg，用户看不到"为什么失败"，也看不到任何"弹过框"的痕迹。
        self._auth_error_text = ""
        self._last_auth_user = ""
        self._password = None  # 本次会话内的明文密码缓存，用于重连自动登录
        self._auth_probed = False  # 已用空凭据探测过服务端是否需要登录（避免准入关闭时仍弹框）
        self._anon_ok = False  # 已确认服务端准入关闭（匿名放行），重连时直接走 probe 不再弹框
        # D1（实现方案 §10）：服务端是否支持挑战-应答（None=未知，首次登录前用 probe
        # 回包里的 proto 字段判定；老服务端无该字段 → False → 走旧版直发口令路径）。
        self._chal_capable = None
        # net-045（2026-10-09）：共享端 proto 次版本。>= VIDEO_SEQ_MINOR 时视频帧
        # 载荷带单调递增序号；低于则按 v2.3 的 10 字节头解。随 probe 结果一并定下。
        self._host_minor = None
        self._expect_seq = False
        self._last_video_seq = None
        self._video_seq_gaps = 0
        #: R8-UI-02（2026-10-10）：本连接的缺口告警是否已发过。一次性标志，
        #: 换连接/切源时复位——一连接一条，避免同一因由的告警刷屏。
        self._gap_warned = False
        # 网络/稳定性参数（从 viewer 配置读取，缺省用安全默认值）
        viewer_cfg = (owner.cfg if owner is not None else {}).get("viewer", {}) or {}
        net_cfg = viewer_cfg.get("net", {}) or {}
        rc_cfg = viewer_cfg.get("reconnect", {}) or {}
        self._rcvbuf = safe_int(net_cfg.get("rcvbuf_kb", 4096), 4096, 0) * 1024
        self._read_idle_s = safe_float(net_cfg.get("read_idle_s", 5.0), 5.0, 0.5, 600.0)
        self._ping_interval = safe_float(viewer_cfg.get("ping_interval_s", 2.0), 2.0, 0.2, 600.0)
        # net-051（v2.5）：质量反馈上报周期（秒）。0 = 关闭上报——共享端将看不到
        # 这一端的体验，ABR 只能退回纯发送侧判据（与 v1.5.0 行为一致）。
        self._fb_interval = safe_float(viewer_cfg.get("feedback_interval_s", 3.0), 3.0, 0.0, 600.0)
        self._backoff_base = safe_float(rc_cfg.get("base_s", 1.0), 1.0, 0.1, 600.0)
        self._backoff_max = safe_float(rc_cfg.get("max_s", 30.0), 30.0, 0.5, 3600.0)
        self._backoff_factor = safe_float(rc_cfg.get("factor", 2.0), 2.0, 1.0, 10.0)
        self._retry_delay = 0.0  # 当前重连等待（指数退避）；成功收帧后归零
        # H.264/H.265(HEVC) 视频解码（host 视频编码路径）；JPEG 回退仍兼容
        self._decoder = codec_mod.VideoDecoder()
        self._dec_lock_obj = None  # 惰性创建，见 _dec_lock()
        self._got_key = False          # 是否已收到关键帧（视频解码起点）
        #: net-017（2026-09-18）：积压追新标志——延迟/批次超阈值时置位，只喂关键帧
        #: 并请求 IDR，直到关键帧到位（否则积压永远消化不完、延迟只增不减）
        self._resync = False
        self._resync_at = 0.0
        # 第 105 条（B6）：解码"代数"。切源/重连时 +1，_decode_video_batch 进入时
        # 快照并逐帧校验——主线程切源会重置解码器，而接收线程可能正在用**旧源**的
        # NAL 循环，若不校验就会把旧源帧喂进新解码器（或把旧源画面贴到新源标签下），
        # 并反复重建解码器。不一致即整批丢弃。
        self._gen = 0
        self._video_unavailable_warned = False  # 第 11 条：解码器不可用只告警一次
        self._key_requested_at = 0.0   # 上次请求关键帧时刻（冷却 0.5s 防刷屏）
        self.video_mode = False        # 当前是否视频编码流（展示用）
        self.cur_codec = CODEC_H264    # 当前视频流编码类型（H.264/HEVC，展示用）
        self.status = "connecting"
        self.fps = 0.0
        self.latency_ms = 0.0  # 时钟同步假设的 ts 差延迟（毫秒，0=暂无）
        self.round_trip_ms = 0.0  # 应用层 ping/pong 往返时延（毫秒，0=未知），展示优先
        self.last_frame = None  # BGR numpy 数组或 None，受 self.lock 保护
        self.frame_serial = 0  # 每收到一帧递增，供主界面判断是否需要重绘
        self.lock = threading.Lock()
        # ---- MultiView 观看组状态 ----
        self._tx_lock = threading.Lock()      # 本连接所有发送共用（ping/控制/上传帧）
        self._share_lock = threading.RLock()  # 共享会话启停串行化
        self.multiview = False                # 对方支持观看组（cap/peers 确认）
        self._cap_event = threading.Event()   # cap/peers 到达置位（set_share 等待）
        self.peers = []                       # [{id,name,addr}]，随 self.lock 读写
        # v2.0 · P1（小队房间）：房间成员全景（**含没在共享的人**）与房间名。
        # `room_members` 为 None 表示"服务端没提供房间信息"（旧版共享端）——
        # 房间区据此显示"服务端未提供房间信息（版本过旧）"，而不是谎称"只有我"。
        self.room_members = None
        self.room_name = ""
        self.watch_source = "local"           # 当前观看源（"local"/"peer:<n>"）
        self.share_enabled = False            # 用户共享开关（不持久化，每次启动默认关）
        self._share = None                    # ScreenShareSession 或 None
        self._running = True
        # 第 108 条（B13）：可中断的退避等待。stop() 置位后接收线程立即退出，
        # 不再睡满退避（默认 30s，配置上限 1h）——否则"删掉再加同一地址"会累积
        # 多个仍在睡的 channel-recv 线程。
        self._stop_evt = threading.Event()
        self._active_sock = None  # 当前活动 socket（控制心跳线程与接收线程共享；断线即清空）
        self._share_sync_timer = None  # 第 61 条：连接后能力确认兜底定时器（stop 时 cancel）
        self._fps_times = []  # 1 秒滑动窗口内各帧的时间戳
        self._latency_samples = []  # 最近 5 帧延迟样本（微秒），用于滑动平均平滑
        # E4（实现方案 §11.4）：30 秒 P50/P95 样本环（≈900 帧@30fps 封顶，防内存漂移），
        # 元素 (monotonic 到达时刻, latency_us)；_p_stats_cache = (算得时刻, p50, p95, n)，
        # 最长 5 秒重算一次（悬浮窗 15ms 轮询直接读缓存）。
        self._latency_ring = deque(maxlen=_LATENCY_RING_MAX)
        self._p_stats_cache = None
        # ---- net-051（v2.5）：质量反馈的本地统计 ----
        # 这些数只用于**上报**给共享端（让共享端知道"这一端看得卡"），不影响本地解码
        # 决策——本地该追新还是追新、该丢 P 帧还是丢 P 帧，判据仍是 _backlog_exceeded。
        #: 解码积压量（毫秒）：相对"本链路历史最优时延"的额外排队延迟。
        #: 0 = 无积压。由 _backlog_exceeded 每次评估时刷新（不只是超阈值时才记）。
        self._fb_backlog_ms = 0.0
        #: 最近一次单帧解码耗时（毫秒）与滑动均值
        self._fb_decode_ms = 0.0
        self._fb_decode_avg_ms = 0.0
        #: 网络丢帧率统计：应收帧数与累计序号缺口
        self._fb_frames_seen = 0
        self._fb_drop_pct = 0.0
        #: 源帧率（由帧的采集时间戳差估出）与算它用的 1 秒滑窗样本
        self._fb_src_fps = 0.0
        self._src_ts_samples = []
        #: 上次上报反馈的时刻（单调钟）
        self._fb_sent_at = 0.0
        threading.Thread(
            target=self._receiver_loop, name="channel-recv", daemon=True
        ).start()

    # ---------- 接收线程 ----------

    def _dec_lock(self):
        """解码器专用锁（惰性创建：测试常用 __new__ 构造 Channel，可能尚未跑 __init__）。

        第 116 条补丁：切源/重连（主线程）set_codec/reset → close()，与接收线程
        _ctx.decode 并发会拆掉正在用的 FFmpeg 上下文（未定义行为）。所有 decoder
        操作都必须持此锁。
        """
        lock = self.__dict__.get("_dec_lock_obj")
        if lock is None:
            lock = threading.Lock()
            self.__dict__["_dec_lock_obj"] = lock
        return lock

    def _invalidate_media(self):
        """作废帧缓存并强制主界面重绘（接收线程状态跃迁时调用）。

        ui-002（2026-09-18）：poll 的"无变化"判据只看 frame_serial，而状态跃迁
        （连接中/需登录/已断开）既不递增 serial 也不清 last_frame——曾出过一帧后
        "已断开，正在重连…"分支永不可达，用户面对静止的最后一帧直到重连成功；
        第 12 条的 fps 衰减同样在"泵退出"路径上失效。三处跃迁点统一经此收口。
        """
        with self.lock:
            self.frame_serial += 1
            self.last_frame = None
        self._reset_stats()   # ui-010：断线/重连即作废旧路径的帧率与延迟样本
        self._note_no_media()
        # net-045：连接换了，序号空间重新开始，必须清基线，
        # 否则新连接的序号会被误判成"巨大缺口"。
        # R8-UI-02：一次性告警标志一并复位——否则新连接再也报不出缺口告警。
        self._last_video_seq = None
        self._video_seq_gaps = 0
        self._gap_warned = False

    def _apply_probe_proto(self, reply):
        """从服务端回包提取 `proto`，定下 `_host_minor` / `_expect_seq` / `_chal_capable`。

        net-045 引入、net-046（2026-10-10）抽成共用方法：三条回包路径都必须过它——
        带凭据的 probe（LOGIN/REGISTER）、挑战应答、以及**准入关闭部署**走的
        `Act.PROBE` 分支。旧实现只在前两条上赋值，准入关闭这一整类部署因此从未
        协商过 v2.4。

        `_expect_seq` 要求 `proto[1]` 是真 int 且不是 bool 才采信：`isinstance(True,
        int)` 为 True，漏判会把 `true` 当成次版本 1 而错开 v2.4 布局。`_chal_capable`
        则**沿用原公式**（只比大小、不查类型）——收窄它会翻转既有部署的判定，那是
        与本条无关的行为变化。

        R8-UI-01（2026-10-10）：公式不变但必须包住 TypeError。服务端回包写成
        `[2, "4"]` / `[2, null]` 时 `proto[1] >= PROTO_CHAL_MIN_MINOR` 抛 TypeError，
        会逃穿本方法被 `_authenticate` 的 except 记成「认证通信失败: '>=' not
        supported between instances of 'str' and 'int'」——用户看不到登录框，每次
        重连复现；而且该次调用是**半更新**的（`_host_minor`/`_expect_seq` 已覆盖、
        `_chal_capable` 停在旧值），三种状态不再自洽。
        用 try 而不是收窄条件：收窄（改成 `host_minor is not None and ...`）会把
        JSON 里的 float 次版本（如 `4.0`）从 True 翻成 False，那是既有部署的判定
        变化；try 只把"不可比类型"归到"能力未知"，其余判定逐字不变。
        非可比类型（str/None/容器）一律视为能力未知 → False，既不抛异常也不误判为
        「不支持挑战-应答」。

        属性访问走 getattr：测试里大量 `Channel.__new__(Channel)` 绕过 `__init__`。
        """
        valid, host_minor = _proto_minor_of(reply)
        self._host_minor = host_minor
        self._expect_seq = bool(
            host_minor is not None and host_minor >= VIDEO_SEQ_MINOR)
        proto = reply.get("proto") if isinstance(reply, dict) else None
        try:
            self._chal_capable = bool(valid and proto[1] >= PROTO_CHAL_MIN_MINOR)
        except TypeError:
            self._chal_capable = False

    def _refresh_host_proto(self, reply):
        """net-049：从回包里**重新**协商共享端的次版本（只更新，不清空）。

        与 `_apply_probe_proto` 的区别是本方法的**语义**：

        - `_apply_probe_proto` 是"首次探测"的**全量落账**：字段缺失即判"能力未知"，
          `_host_minor=None` / `_expect_seq=False` / `_chal_capable=False`。
        - `_refresh_host_proto` 是"连接期间的一次刷新"：**只有回包确实带了可用的
          proto 时才更新**，字段缺失就**原样保留**——因为回包的 proto 字段是
          **可选**的（1.5.0 / 1.6.0 的登录成功回包就不带它），一缺就清空会把刚从
          probe / CHAL 读到的正确值抹掉。

        为什么需要它（net-049，2026-10-24）：`_chal_capable` 是**跨连接持久缓存**，
        一旦置位，后续重连走挑战-应答分支、**不再读回包里的 proto**，于是
        `_expect_seq` 与 `_host_minor` 永远停在第一次探测时的值——共享端换版本
        （或换地址、换机器）之后，观看端仍按旧次版本解帧。这是一条**静默失同步**：
        net-048 修好后它的后果已降级为"序号遥测字段不更新"，但失同步本身仍在。

        CHAL 回包（host 的 `_issue_challenge` 一直带 proto）与 net-049 之后的
        AUTH_RESULT 回包（统一出口 `_auth_msg_body`，必带 proto）都提供了重新
        协商的机会，把它们读进来就完成了"每次连接重新协商"。

        本方法**不动 `_chal_capable`**：那是"服务端是否实现挑战-应答"的结论，
        由 probe 路径判定，与次版本无关。在这里改它会把 1.5.0 服务端**不带 proto
        的登录成功回包**误读成"不支持挑战-应答"，从而在下次重连时永久拒绝明文
        口令（auth-003 想要防的那件事，反而被自己引入）。
        """
        valid, host_minor = _proto_minor_of(reply)
        if not valid:
            return False
        self._host_minor = host_minor
        self._expect_seq = bool(
            host_minor is not None and host_minor >= VIDEO_SEQ_MINOR)
        return True

    def _note_video_seq(self, seq):
        """net-045（2026-10-09）：登记收到的帧序号，统计丢帧缺口。

        序号为 None 表示对端是 v2.3（无序号）或该帧经回退按旧布局解出——两种情况
        都无法判断丢帧，直接忽略。

        增量用 `(seq - last) & 0xFFFFFFFF` 算，因此 32 位回绕（4.29e9 帧，按 30fps
        约 4 天不断流）不会误报成巨大缺口。

        **本函数目前只做遥测**（R8-UI-02，2026-10-10）：累计缺口唯一的消费者是
        "跨过一个 GOP 量级（`_GAP_WARN_THRESHOLD`）时打一条一次性 warning"，
        序号**不参与**解码决策——net-045 声称的"把整段重置降级为丢弃到下一个
        可解码点"尚未实现。为什么现在不做：最小可解码点的判定需要知道"这一批帧里
        从哪一帧起参考链还完整"，而批次已经进了 `_decode_video_batch` 的逐帧循环，
        要做就得把批次切成"可解前缀 + 待丢弃后缀"并让解码器状态与之对齐，属独立设计
        （涉及 `_got_key`、`_resync`、`needs_keyframe` 三处门控的交互）。在那之前
        不改解码路径，避免把网络抖动升级成整段花屏。

        告警按**每条连接只报一次**落地：一旦累计缺口跨过 `_GAP_WARN_THRESHOLD` 就置位
        一次性标志，直到换连接（`_invalidate_media`）或切源（`switch_source`）才复位。
        为什么不用"缺口比上次告警时又多了阈值"那种可重复触发的口径：一次链路抖动
        （一次重传风暴）能让缺口在几帧内连跨多个量级，那样会按量级刷出多条同因告警，
        而它们对排查的价值完全相同——留第一条、带上是时的累计值就够。
        """
        if seq is None:
            return
        last = getattr(self, "_last_video_seq", None)
        if last is not None:
            delta = (seq - last) & 0xFFFFFFFF
            # delta==0 是重传（同一序号又来一遍），delta 极大说明回绕/换流，都不算丢帧
            if 1 < delta < 0x80000000:
                gap = delta - 1
                self._video_seq_gaps = getattr(self, "_video_seq_gaps", 0) + gap
                # net-051：反馈用的丢帧计数**按上报周期清零**（`_video_seq_gaps` 是
                # 累计值，只适合看趋势；判"现在卡不卡"必须看最近一个周期的丢帧率）。
                self._fb_gaps = getattr(self, "_fb_gaps", 0) + gap
                self._maybe_warn_video_seq_gaps()
        self._last_video_seq = seq
        # net-051：应收帧计数（丢帧率的分母）。与 `_fb_gaps` 一起在每次上报后清零。
        # 这里不做加锁——两个计数都是估算用的观感数据，丢掉一帧不影响结论。
        self._fb_frames_seen = getattr(self, "_fb_frames_seen", 0) + 1

    def _note_src_fps(self, ts_us):
        """由**相邻帧的采集时间戳差**估出源帧率。

        为什么不能直接用 `self.fps`（显示帧率）来判"解码受限"：解码受限时
        观看端**显示**的帧率恰恰是掉下来的那个数——源 30fps、每帧解码 30ms 时
        观看端只显示 15fps，用 15fps 算预算（66ms）会把"解码 30ms"判成
        "只占 45%、不紧张"，于是共享端去降码率——而降码率对解码受限完全无效。
        源帧率必须从**源侧的时间戳**（本批帧的采集时刻）算，那是发送端的节奏，
        不受本机解码速度影响。

        实现：一个 1 秒滑动窗口的 (采集时刻) 样本，窗口内相邻差值的倒数即源帧率。
        时间戳是**源端的墙钟**（采集时刻），两端时钟偏差是常量，对"差值"无影响。
        """
        now = time.monotonic()
        samples = getattr(self, "_src_ts_samples", None)
        if samples is None:
            samples = self._src_ts_samples = []
        samples.append((now, int(ts_us)))
        cutoff = now - 1.0
        while samples and samples[0][0] <= cutoff:
            samples.pop(0)
        if len(samples) < 2:
            return
        span_us = samples[-1][1] - samples[0][1]
        if span_us <= 0:
            return
        # 样本数 - 1 个间隔
        self._fb_src_fps = (len(samples) - 1) * 1_000_000.0 / float(span_us)

    def _maybe_warn_video_seq_gaps(self):
        """累计缺口跨过阈值时告警一次（带频道名与累计值），每条连接至多一条。

        R8-UI-02（2026-10-10）：修前 `_video_seq_gaps` 全仓**零读取点**——既不进
        日志也不进状态栏，序号信息解包后即被丢弃，丢帧/错序对上层完全不可观测。
        这里给出最小消费者（告警是**唯一**消费点，序号仍不参与解码决策，见
        `_note_video_seq` 的 docstring）。

        阈值与标志都按"替身也能取到"的方式访问：阈值是**模块级常量**（与
        `_LATENCY_RING_MAX` 同款，不是实例属性），标志走 `getattr(..., False)`——
        测试里大量 `Channel.__new__(Channel)` 绕过 `__init__`，只在 `__init__` 里
        存在的属性会让这些替身炸掉（见 `_apply_probe_proto` 的 docstring 口径）。
        """
        if getattr(self, "_gap_warned", False):
            return
        gaps = getattr(self, "_video_seq_gaps", 0)
        if gaps < _GAP_WARN_THRESHOLD:
            return
        self._gap_warned = True
        log.warning("频道[%s] 视频帧序号缺口累计 %d 帧——链路丢帧或错序，"
                    "画面可能出现参考链断裂后的花屏/冻结",
                    self.name, gaps)

    def _receiver_loop(self):
        """接收线程主循环：解析地址 → 连接 → 握手 → 实时收帧；异常时指数退避重连。

        稳定性：无新数据超过 read_idle_s 判定连接停滞；成功后重置退避；
        及时性：用缓冲区逐条解析协议消息，一次循环只解码缓冲区里最新的一帧，
        天然丢弃突发积压的中间帧（防止解码积压放大端到端延迟）。
        """
        while self._running:
            # ui-002：进入新一轮连接即作废旧帧缓存，断线期间悬浮窗不得定格最后一帧
            self.status = "connecting"
            self._invalidate_media()
            sock = None
            try:
                host, port = parse_addr(self.addr)
                # 等待 mainloop 启动后再建立连接：若在首启向导期间连接，服务端 auth_timeout
                # 会在用户尚未看到登录框时就断开连接，导致后续登录必然失败
                if self.owner is not None:
                    ready = getattr(self.owner, "_mainloop_ready", None)
                    if ready is not None and not ready.is_set():
                        log.info("频道[%s] 等待界面就绪后连接 %s:%d …", self.name, host, port)
                        ready.wait(timeout=60)
                        if not self._running:
                            break
                log.info("频道[%s] 正在连接 %s:%d …", self.name, host, port)
                sock = socket.create_connection((host, port), timeout=10)
                tune_socket(sock, rcvbuf=self._rcvbuf, keepalive=True, keepalive_idle=60)
                # C15（2026-09-11）：把"隧道不可达"报成可归因的错误。`recv_exact` 在
                # "TCP 已建立但对端不发数据即关闭"时抛「连接提前关闭，收到的数据不完整」，
                # 而这句话在**隧道/端口映射没指向共享端、frpc 未运行、共享端崩溃**三种
                # 完全不同的故障下都会出现，且共享端在这三种情况下都不留日志——用户只能
                # 在两端之间盲猜（本次 A0 故障即因此拖延定位）。
                try:
                    client_handshake(sock)
                except Exception as e:
                    raise ConnectionError(
                        "%s · TCP 已连通但未收到服务端握手：通常是内网穿透/端口映射没有"
                        "指向共享端的监听端口（樱花 frpc 日志会写「连接映射目标 "
                        "[tcp://localhost:PORT] 失败」），也可能共享端未启动、或只监听了"
                        "另一地址族（如 IPv4 回环而 frpc 走 ::1）" % e) from e
                # auth-017（2026-09-20）：探测标记必须**按连接**复位。旧实现它是频道级
                # 且只置一次，于是"上一次输错口令"之后的重连把 `_ask_credentials()`
                # 当成该连接的**首条消息**——而 host 的首消息档只有 30 秒
                # （AUTH_FIRST_MSG_S），从握手完成就开始计时，把用户输入口令的时间也算进
                # 去（观看端内部最长 60s 等界面就绪 + 120s 等输入）。用户超过 30 秒才
                # 按确定 → sendall 仍成功但 host 的 recv 已超时 → "认证通信失败"、弹框
                # 作废、循环往复。先探测可让 host 走 150 秒的"等凭据输入"档。
                # ui-026（2026-09-20）：本轮认证前清空 auth_msg，认证失败时**保留**
                # _authenticate 写入的具体原因（旧实现在下面无条件覆写成套话，
                # 10 条分支里的"服务端版本过旧""挑战参数异常""认证通信失败"等真因
                # 在面板/poll/日志三处全部不可见）。
                self._auth_probed = False
                self.auth_msg = ""
                if not self._authenticate(sock):
                    self.status = "auth"
                    self.auth_msg = self.auth_msg or "需要登录后观看"
                    self._invalidate_media()   # ui-002：不得让旧画面盖住"需要登录"提示
                    log.warning("频道[%s] 未通过认证（%s）", self.name, self.auth_msg)
                    raise ConnectionError("认证未通过")
                # 认证阶段设置的 socket 超时（connect 10s / 认证 5s）在进入接收循环前复位：
                # 接收循环用 select 门控 recv，残留超时可能让慢速合法连接被误判为停滞
                try:
                    sock.settimeout(None)
                except OSError:
                    pass
                self._active_sock = sock
                # 心跳/测 RTT 线程：每 ping_interval 发一次 ping，pong 由接收循环解析。
                # 显式传入本次连接的 socket：旧连接的心跳线程不随 _active_sock 复用到新连接
                threading.Thread(
                    target=self._control_ping_loop, args=(sock,),
                    name="channel-ping", daemon=True,
                ).start()
                log.info("频道[%s] 连接成功，开始接收画面", self.name)
                self.status = "receiving"
                self.video_mode = False
                self._got_key = False
                # net-042（2026-09-24）：追新状态必须随重连复位——旧实现只在 __init__ /
                # switch_source / 关键帧到位三处清它，重连路径不清：新连接首个巡检窗口
                # 判据（`_resync and now - _resync_at >= 阈值`）立即成立，而退避
                # （_retry_delay 收帧即归零）压不住重连，链路正常也会反复断连。
                self._resync = False
                self._resync_at = 0.0
                self._gen = getattr(self, "_gen", 0) + 1   # 第 105 条（B6）：作废在途批次（旧连接的 NAL）
                # 第 116 条（C6）：重连尽量复用已有解码上下文（flush_buffers），
                # 编码类型变化时才 set_codec 重建；原先每次重连都 new VideoDecoder。
                # 持 _dec_lock：接收线程可能正卡在 decode() 里。
                with self._dec_lock():
                    self._decoder.set_codec(self.cur_codec)
                    self._decoder.reset()
                # MultiView：重置能力状态并发 cap_probe；host 侧新连接默认 local，
                # 若上次在观看 peer 源则重新订阅；成功后按需自动重启共享
                self.multiview = False
                self._cap_event.clear()
                try:
                    # 第 100 条：三条消息各自有界（_send_locked），避免对端不读时
                    # 接收线程在连接初始化阶段就无限阻塞。
                    self._send_locked(sock, {"action": Act.REQ_KEYFRAME, "t": time.time_ns()})
                    self._send_locked(sock, {"action": Act.CAP_PROBE})
                    if self.watch_source != "local":
                        self._send_locked(sock, {"action": Act.WATCH,
                                                 "source": self.watch_source})
                except (OSError, ValueError):
                    pass
                # 第 61 条：定时器设为 daemon 并登记句柄，stop() 时 cancel。否则非守护
                # 定时器会让解释器退出多等 2 秒，且若在 teardown 后触发会调 _start_share
                # 在窗口销毁期间新開上传会话、向正在关闭的 socket 发送。重连先 cancel 旧定时器。
                if self._share_sync_timer is not None:
                    self._share_sync_timer.cancel()
                self._share_sync_timer = threading.Timer(
                    2.0, self._share_sync_after_connect, args=(sock,))
                self._share_sync_timer.daemon = True
                self._share_sync_timer.start()
                self._notify_owner_peers()
                # C2（实现方案 §7 第 2 步）：select 1s + recv + bytearray 累积 +
                # 逐条排空的骨架并入 common.message_pump（与 host._client_recv_loop
                # 共用一份）；停滞判定、关键帧请求、批解码语义仍留在下面的回调里，
                # 第 2/7/12/57 条行为逐分支不变。
                last_rx = time.monotonic()
                last_media_rx = last_rx  # 最近一次收到画面帧（第 2/12 条用）
                latest_jpeg = None       # (ts, jpeg_bytes)
                video_batch = []         # [(ts, codec, flags, nal)]，按到达顺序

                def _on_idle(now, buf):
                    # net-034/035 的兜底：追新靠对端回 IDR，若对端迟迟不回（编码器
                    # 半死、need_key 门控互锁），追新模式会把画面无限期钉在黑屏上。
                    # 追新 5 秒仍没等到关键帧 → 判定这条链路救不回来，重连。
                    if (getattr(self, "_resync", False)
                            and now - getattr(self, "_resync_at", 0.0)
                            > self._BACKLOG_RESYNC_GIVEUP_S):
                        raise ConnectionError(
                            "追新后 %.0f 秒未收到关键帧，重连恢复画面"
                            % self._BACKLOG_RESYNC_GIVEUP_S)
                    # 第 12 条：超过 1 秒无画面帧则衰减 fps，避免死频道锁存旧帧率
                    if now - last_media_rx > 1.0:
                        self._note_no_media()
                    # 第 2 条：连接活着（pong 在流）但长时间收不到画面帧 → 主动请求
                    # 关键帧，打破「need_key 门控 + 仅解码失败才请求 + pong 击败停滞
                    # 检测」三者叠加导致的画面永久定格（状态仍显示 receiving）。
                    if (self.status == "receiving"
                            and now - last_media_rx > self._read_idle_s):
                        self._request_keyframe(sock)
                    # 完全无任何数据（含 pong）超过阈值：判定连接停滞，退出重连
                    if now - last_rx > self._read_idle_s:
                        raise ConnectionError(
                            "%.0f 秒未收到数据，判定连接停滞" % self._read_idle_s)
                    return None

                def _on_rx(now):
                    # net-036（2026-09-20）：旧实现由泵在**每个 recv 分块**上调这里，
                    # 于是 last_rx 按字节刷新——对端（含被劫持的隧道中转）每 5 秒内
                    # 滴 1 字节即可让停滞判定永不成立，频道被钉在 status="receiving"
                    # + 画面定格。改由 _on_buf 在"消费掉完整消息"时刷新（与 host 侧
                    # net-015 同口径）。
                    nonlocal last_rx
                    last_rx = now

                def _on_buf(event, buf, now, n_msgs=0):
                    if event == "post" and n_msgs > 0:
                        _on_rx(now)

                def _on_tick(now, buf):
                    # net-036 + net-030：停滞判定旧实现只在 select 空转满 1 秒时评估，
                    # 持续滴字节的对端让 `not r` 永不成立 → 判据一次都不跑。
                    if now - last_rx > self._read_idle_s:
                        raise ConnectionError(
                            "%.0f 秒未收到完整消息，判定连接停滞" % self._read_idle_s)
                    return None

                def _on_eof():
                    raise ConnectionError("连接关闭")

                def _on_chunk():
                    nonlocal latest_jpeg
                    latest_jpeg = None
                    del video_batch[:]
                    # net-035：批内跨度比判据需要"本批第一帧的到达时刻"（本端单调钟）
                    self._batch_first_at = time.monotonic()

                def _on_message(kind, payload, raw):
                    nonlocal latest_jpeg
                    # 第 7 条：JPEG 各帧独立可解，只留最新一份；H.264/HEVC 必须按序
                    # 解码批次内全部帧以维持参考帧链（丢中间帧会花屏/拖影直到下一个
                    # 关键帧），故视频帧收集成有序列表逐帧喂解码器。
                    if kind == MSG_VIDEO:
                        try:
                            # net-045（2026-10-09）：按协商布局解（末位 seq）。
                            # 用 parse_video_auto 而不是 parse_video：布局无法自描述，
                            # 而旧版 share.py 的共享者可能经新版 host 中继过来，
                            # auto 会按 Annex-B 起始码强度自动回退，避免把 NAL 前 4 字节
                            # 当序号吃掉、整帧变花屏且无任何报错。
                            ts, codec, flags, nal, seq = parse_video_auto(
                                payload,
                                expect_seq=getattr(self, "_expect_seq", False))
                        except ValueError:
                            return None
                        self._note_video_seq(seq)
                        video_batch.append((ts, codec, flags, nal))
                        # net-051：源帧率由**源的采集时间戳**估（不是本机显示帧率——
                        # 解码受限时显示帧率恰恰是掉下来的那个数，用它会判反）。
                        self._note_src_fps(ts)
                    elif kind == MSG_FRAME:
                        if len(payload) < 8:
                            log.warning("频道[%s] 帧 payload 过短，跳过", self.name)
                            return None
                        (ts,) = struct.unpack(">Q", payload[:8])
                        latest_jpeg = (ts, payload[8:])
                    else:  # MSG_CTRL
                        self._handle_ctrl(payload)
                    return None

                def _on_batch(buf):
                    nonlocal last_media_rx
                    if video_batch:
                        last_media_rx = time.monotonic()  # 收到画面帧（第 2/12 条）
                        self._check_backlog(sock, video_batch)
                        self._decode_video_batch(sock, video_batch)
                    elif latest_jpeg is not None:
                        last_media_rx = time.monotonic()  # 收到画面帧（第 2/12 条）
                        ts, data = latest_jpeg
                        self.video_mode = False
                        frame = cv2.imdecode(
                            np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR
                        )
                        if frame is not None:
                            self._store_frame(frame, ts)
                            self._retry_delay = 0.0
                        else:
                            log.warning("频道[%s] 帧解码失败，跳过该帧", self.name)

                message_pump(sock,
                             should_stop=lambda: not self._running,
                             on_idle=_on_idle, on_rx=None, on_eof=_on_eof,
                             on_buf=_on_buf, on_tick=_on_tick,
                             on_chunk=_on_chunk, on_message=_on_message,
                             on_batch=_on_batch)
            except Exception as exc:
                self._active_sock = None
                log.warning("频道[%s] 连接断开: %s", self.name, exc)
            finally:
                if self.status != "auth":
                    self.status = "disconnected"
                self._active_sock = None
                # ui-002：断线即作废旧帧缓存并衰减 fps——否则"已断开，正在重连…"
                # 永不可达，用户面对定格画面把断线误当成"画面卡住"
                self._invalidate_media()
                # 断线瞬间停止共享上传（复用新连接时按开关自动重启）
                self._stop_share()
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            if not self._running:
                break
            # 失败后指数退避：1 → 2 → 4 → … → 上限（首连失败也按 base 起步）
            if self._retry_delay <= 0:
                self._retry_delay = self._backoff_base
            log.info("频道[%s] %.1f 秒后重新连接…", self.name, self._retry_delay)
            # 第 108 条（B13）：Event.wait 替代 sleep —— stop()/request_stop() 置位后
            # 立刻返回并退出循环，线程回收即时。
            if self._stop_evt.wait(self._retry_delay):
                break
            self._retry_delay = min(
                self._retry_delay * self._backoff_factor, self._backoff_max)

    def _send_locked(self, sock, obj, timeout=5.0):
        """在 _tx_lock 内发送一条控制消息，并把 sendall 的阻塞时间收紧到 timeout 秒。

        第 100 条：接收循环把共享 socket 置为阻塞（None），而 ping/req_keyframe/watch/
        unshare 这些控制发送既无超时、又可能由接收线程自己发起（_request_keyframe 在
        停滞分支里被调用）。对端停止读取时 sendall 会阻塞到 TCP 重传超时（几十秒到
        数分钟），于是 select 停滞检测与重连全部失效、画面永久定格。这里临时收紧、
        finally 还原（与 share.py 的 _send_msg 同一不变量：接收循环的阻塞基线必须保持）。

        对不支持 gettimeout/settimeout 的替身 socket（测试）自动跳过收紧与还原。
        """
        with self._tx_lock:
            prev = None
            saved = False
            try:
                prev = sock.gettimeout()
                saved = True
            except Exception:
                saved = False
            if saved:
                try:
                    sock.settimeout(timeout)
                except Exception:
                    saved = False
            try:
                send_msg(sock, obj)
            finally:
                if saved:
                    try:
                        sock.settimeout(prev)
                    except Exception:
                        pass

    def _send_ctrl_async(self, obj, timeout=2.0):
        """fire-and-forget 控制消息：丢给短生命周期工作线程发送（ui-009，2026-09-18）。

        Tk 主线程直接同步 `_send_locked`（锁内 sendall 最长 5s）时，对端停读会让
        整个界面冻结 5–10 秒；UNSHARE 这类不需要回执的消息经此发送，主线程只付
        一次线程启动成本。发送失败由接收循环的重连逻辑自然兜底。
        """
        sock = self._active_sock
        if sock is None:
            return False
        threading.Thread(
            target=self._send_ctrl_worker, args=(sock, obj, timeout),
            name="channel-ctrl-send", daemon=True,
        ).start()
        return True

    def _send_ctrl_worker(self, sock, obj, timeout):
        try:
            self._send_locked(sock, obj, timeout=timeout)
        except (OSError, ValueError):
            pass

    def _control_ping_loop(self, sock):
        """心跳/测 RTT 控制线程：周期发送 ping 到服务端，pong 由接收循环解析。

        线程绑定创建时的 socket：一旦该连接断开（_active_sock 不再是本 socket），
        立即退出；重连后由新连接的心跳线程接管，避免多次重连累积多个 ping 线程
        同时对同一连接发心跳。

        net-051（v2.5）：同一条线程顺带承担**质量反馈上报**，两个周期各自独立。
        为什么不另起一个线程：每条连接已经有一个控制线程，再加一个只是把线程数
        翻倍；这里改成"睡到下一个 ping 或反馈时刻"，谁先到就发谁。
        为什么反馈要独立于心跳周期：心跳周期是用户可配的（`ping_interval_s` 最大
        600 秒），照它走的话反馈可能几分钟才发一次，共享端那边就成了瞎的。
        """
        last_ping = 0.0
        last_fb = 0.0
        fb_interval = getattr(self, "_fb_interval", 0.0)
        while self._running:
            if self._active_sock is not sock:
                return  # 连接已重建/断开：旧连接的控制线程退出
            now = time.monotonic()
            nxt_ping = last_ping + self._ping_interval
            nxt_fb = (last_fb + fb_interval) if fb_interval > 0 else float("inf")
            wait = min(nxt_ping, nxt_fb) - now
            if wait > 0:
                # 用 _stop_evt.wait 而不是 time.sleep：退出时能立刻醒来。
                # 旧实现 time.sleep(0.5) 最多让线程多活半秒——单独看无所谓，
                # 但这条线程同时管着心跳与反馈，停不干净会让"退出后仍在发包"
                # 这种怪事偶尔出现。
                stop_evt = getattr(self, "_stop_evt", None)
                if stop_evt is not None:
                    if stop_evt.wait(min(wait, 0.5)):
                        return
                else:
                    time.sleep(min(wait, 0.5))
                continue
            if now >= nxt_ping:
                last_ping = now
                try:
                    t = time.time_ns()
                    # net-041（2026-09-24）：RTT 必须用**单调钟**测——旧实现在 PONG 侧用
                    # 墙钟相减，系统时间回拨幅度一旦超过真实 RTT，每个 pong 都算出负值被
                    # `0 < rtt_ms` 丢弃，`round_trip_ms` 永久锁存旧值，而
                    # `effective_latency_ms()` 优先取 RTT/2 → 延迟长期假显示。
                    # wire 上仍带墙钟 t（协议不变），本地另记一份单调时刻按 t 配对。
                    self._note_ping_sent(t, time.monotonic())
                    self._send_locked(sock, {"action": Act.PING, "t": t})
                except (OSError, ValueError):
                    return  # 连接已断/发送超时，接收循环会负责重连
            if now >= nxt_fb:
                last_fb = now
                try:
                    payload = self._feedback_payload()
                except Exception as e:
                    # 反馈组装里的任何意外**不许**杀死这条线程——它同时管着心跳，
                    # 一旦死了整条连接的 RTT 统计与"重连后自动补发"都没了，而症状
                    # 是"延迟一直显示 0、连着重连"，极难往反馈功能上想。
                    # 记一条日志继续跑（下一个周期再试）。
                    #
                    # 注意这里的 except 范围**只包组装**：发送失败（连接已断）
                    # 另算，那时要退出线程。顺序也不能反——把 ValueError 归进
                    # "发送失败"那一档的话，组装时的 ValueError 会顺手把线程带走。
                    log.warning("频道[%s] 质量反馈组装异常（已跳过本轮）：%s",
                                self.name, e)
                    continue
                try:
                    self._send_locked(sock, payload)
                except (OSError, ValueError):
                    return  # 发送失败即连接已断

    def _note_ping_sent(self, t, mono=None):
        """记录一次 ping 的发出时刻（net-041：RTT 用单调钟配对，键为 wire 上的 t）。

        只保留最近 4 条，避免长连接下无界增长。
        """
        if mono is None:
            mono = time.monotonic()
        table = getattr(self, "_ping_mono", None)
        if table is None:
            table = self._ping_mono = {}
        table[int(t)] = mono
        while len(table) > 4:
            table.pop(min(table), None)

    def _pop_ping_sent(self, t):
        table = getattr(self, "_ping_mono", None)
        if not table:
            return None
        return table.pop(int(t), None)

    def _request_keyframe(self, sock):
        """向服务端请求关键帧（带 0.5s 冷却），用于首连/丢关键帧/花屏快速恢复。

        ui-011（2026-09-18）：冷却用**单调钟**——墙钟后跳会让
        `now - _key_requested_at < 0.5` 长期为真，关键帧自救被永久静默（画面
        花屏后只能等下一个自然 GOP）。
        """
        now = time.monotonic()
        if now - self._key_requested_at < 0.5:
            return
        self._key_requested_at = now
        try:
            self._send_locked(sock, {"action": Act.REQ_KEYFRAME, "t": time.time_ns()})
        except (OSError, ValueError):
            pass

    #: net-017（2026-09-18）：判定"积压"的两个信号。
    #: net-034 / net-035（2026-09-20）重做：两个判据原来都建立在**两端墙钟差**上——
    #:   ① `lag_us = 本机墙钟 − 共享端采集时刻`，全仓没有时钟同步，共享端时钟只要比
    #:      观看端**慢** ≥2.5 秒，每轮 recv 都判成积压 → 重置解码器 + 丢 P 帧，
    #:      10 秒冷却只是把现象变成"每 10 秒黑一次"，永不解除（误触发）；
    #:   ② `len(batch) >= 12` 受单次 `recv(65536)` 上限制约，默认 2500kbps@30fps
    #:      约 10417 B/帧 → 一次 recv 只装得下约 6 帧，判据在默认档**恒不可达**；
    #:      而延迟窗上界 10s 又让"真的积压超过 10 秒"这一最严重区间被当脏数据排除
    #:      （漏触发）。net-017 登记的原症状"延迟可爬升至秒级且永不回落"因此仍在。
    #: 现在两条判据都改成**只含本端单调钟与对端时钟的差值**（时钟偏移互相抵消）：
    #:   ① 时延增量：观测值 d = 本端到达(单调钟) − 帧采集时刻(对端钟)。对端钟的固定
    #:      偏移在 d−d_min 中抵消，d 相对"历史最优"的增量就是排队积压；无上下界。
    #:   ② 批内跨度比：批次首末帧的**采集时刻差**（对端钟的差，偏移抵消）若明显大于
    #:      它们的**到达时刻差**（本端钟），说明这一批是积压后一次性涌到的。
    _BACKLOG_LAG_US = 2_500_000
    _BACKLOG_COOLDOWN_S = 10.0
    _LAG_BASELINE_RENEW_S = 60.0
    _BACKLOG_RESYNC_GIVEUP_S = 5.0

    def _backlog_exceeded(self, now_m, batch):
        """返回 (是否判定积压, 说明串)。只使用本端单调钟与"钟差/钟差之差"。

        net-051（v2.5）：除了判"是否积压"，这里还把**积压量**（毫秒）记到
        `self._fb_backlog_ms`——那是上报给共享端的数（共享端据此决定要不要降档）。
        两条判据量的不是同一件事：
          ① 时延增量（extra_s）：相对"历史最优时延"的额外排队延迟，**需要基线**，
             基线刚刷新时为 0；
          ② 批内跨度比：这一批帧覆盖了多长的采集侧时间、却只用了多短的到达时间，
             多出来的那截就是"一次性涌到"的排队量，**不需要基线**（首帧即可用）。
        取两者的较大值。追新模式（`_resync`）下即使观测延迟已回落也照实报一个
        不小于阈值的量——那一端此刻确实正在"卡住后恢复"，报 0 反而是撒谎。
        """
        ts_last = int(batch[-1][0])
        d = now_m - ts_last / 1e6          # 含固定钟差，但下面只用它的**差值**
        base = getattr(self, "_lag_base_d", None)
        # 基线更新：时延变小 = 出现了"最优链路"；另外周期性重估，防对端钟被 NTP
        # 往回校导致基线永久偏低。
        # 注意（本函数最初的实现过错）：**不能**在更新基线后直接 return —— 积压突发
        # 时采集侧时间戳一口气追上来，d 恰恰会**骤降**，于是"变小即返回"把判据②
        # 整条遮住，等于又造了一个 net-035 式的死区。这里只把 extra_s 归零，
        # 让两条判据每次都评估。
        if (base is None
                or now_m - getattr(self, "_lag_base_at", 0.0) > self._LAG_BASELINE_RENEW_S
                or d < base):
            self._lag_base_d = d
            self._lag_base_at = now_m
            extra_s = 0.0
        else:
            extra_s = d - base
        backlog_s = max(0.0, extra_s)
        if extra_s > self._BACKLOG_LAG_US / 1e6:
            self._note_backlog_ms(backlog_s)
            return True, "时延比基线多 %.1f 秒" % extra_s
        if len(batch) >= 2:
            # 批内跨度比：采集时刻差 vs 到达时刻差（两个都是"差"，与绝对钟无关）
            sender_span = (ts_last - int(batch[0][0])) / 1e6
            local_span = now_m - getattr(self, "_batch_first_at", now_m)
            span_excess = sender_span - local_span
            if span_excess > backlog_s:
                backlog_s = span_excess
            if span_excess > self._BACKLOG_LAG_US / 1e6:
                self._note_backlog_ms(backlog_s)
                return True, ("本批 %d 帧覆盖采集侧 %.1f 秒、却只在 %.2f 秒内到达"
                              % (len(batch), sender_span, max(0.0, local_span)))
        self._note_backlog_ms(backlog_s)
        return False, ""

    def _note_backlog_ms(self, seconds):
        """记录当前积压量（秒→毫秒），并处理追新模式下的"不小于阈值"下限。

        追新模式（`_resync`）说明这一端**正在**卡住后恢复：此刻观测到的时延可能已经
        回落（因为中间帧被丢了），但用户体验仍是坏的。照实报 0 等于让共享端以为
        "这一端没问题"，于是继续按满码率发——那正是我们要修的场景。
        """
        ms = max(0.0, float(seconds) * 1000.0)
        if getattr(self, "_resync", False):
            ms = max(ms, self._BACKLOG_LAG_US / 1000.0)
        self._fb_backlog_ms = ms

    def _note_decode_ms(self, ms):
        """记录单帧解码耗时（毫秒），并维护一个滑动均值。

        均值用 0.8/0.2 的指数平滑：解码耗时是抖动的（关键帧比 P 帧贵一个量级），
        取瞬时值会让"解码受限"的判定跟着 GOP 抖动，取长窗口均值又跟不上突发。
        """
        try:
            ms = float(ms)
        except (TypeError, ValueError):
            return
        prev = getattr(self, "_fb_decode_avg_ms", 0.0)
        self._fb_decode_avg_ms = ms if prev <= 0 else (prev * 0.8 + ms * 0.2)
        self._fb_decode_ms = ms

    def _feedback_payload(self):
        """组装本端的质量反馈报文（字段口径见 common.FEEDBACK_FIELDS）。

        丢帧率按**本次上报周期**计算：`_fb_gaps`（帧序号缺口）与 `_fb_frames_seen`
        （收到的帧数）在组装后一并清零，下个周期重新统计。累计值不适合判"现在卡
        不卡"——一条半小时前的抖动会把之后所有周期的丢帧率都拉高。

        计数不加锁：两个整数计数器，丢一次自增最多让丢帧率偏差千分之一，
        而加锁会给接收线程的每帧路径上多一个争用点。
        """
        gaps = getattr(self, "_fb_gaps", 0)
        seen = getattr(self, "_fb_frames_seen", 0)
        total = gaps + seen
        drop_pct = (gaps * 100.0 / total) if total > 0 else 0.0
        self._fb_gaps = 0
        self._fb_frames_seen = 0
        # 留一份给 UI 读（清零的是计数，不是这个已算好的比率）
        self._fb_drop_pct = drop_pct
        with self.lock:
            fps = self.fps
        return {
            "action": Act.FEEDBACK,
            "fps": round(float(fps), 1),
            "src_fps": round(float(getattr(self, "_fb_src_fps", 0.0)), 1),
            "lat_ms": round(self.effective_latency_ms(), 1),
            "rtt_ms": round(float(self.round_trip_ms), 1),
            "backlog_ms": round(float(getattr(self, "_fb_backlog_ms", 0.0)), 1),
            "drop_pct": round(drop_pct, 2),
            "decode_ms": round(float(getattr(self, "_fb_decode_avg_ms", 0.0)), 2),
        }

    def _check_backlog(self, sock, batch):
        """积压检测（net-017，net-034/035 重做）：落后明显时进入追新模式。

        docstring 曾声称"天然丢弃突发积压的中间帧"，但实现为保参考帧链必须逐帧解码
        ——解码慢于到达时积压只能在 socket 缓冲里越堆越多，延迟爬升且永不回落。
        这里检测到积压即重置解码器、请求关键帧，并让后续批次只喂关键帧直到 IDR
        到位（参考链反正已断，跳过 P 帧可瞬间消化积压）。

        net-051：**先评估再判冷却**——冷却期内不再重置解码器，但积压量仍要刷新，
        否则上报给共享端的是十分钟前的旧值（冷却 10 秒、基线 60 秒，量级差得远）。
        """
        now_m = time.monotonic()
        lagged, why = self._backlog_exceeded(now_m, batch)
        if now_m - getattr(self, "_resync_at", 0.0) < self._BACKLOG_COOLDOWN_S:
            return
        if not lagged:
            return
        self._resync_at = now_m
        self._resync = True
        try:
            with self._dec_lock():
                self._decoder.reset()
        except Exception:
            pass
        self._got_key = False
        self._request_keyframe(sock)
        log.warning("频道[%s] 检测到解码积压（本批 %d 帧，%s），"
                    "进入追新模式：只收关键帧直到恢复",
                    self.name, len(batch), why)

    def _decode_video_batch(self, sock, batch):
        """按到达顺序解码一批 H.264/HEVC 帧（第 7 条）。

        旧路径对一个 recv 批次只解码最新一帧、丢弃中间帧——对 JPEG 无害（各帧独立），
        对 H.264 会打断参考帧链：被跳过的 NAL 不喂解码器，后续 P 帧对错误参考解码出
        花屏/拖影，直到下一个关键帧（约 2 秒）才清。这里把批次内全部 NAL 依序喂给
        有状态解码器以维持参考链，只把最后一帧成功解码的结果存为显示帧。
        """
        if not self._decoder.available:
            # 第 11 条：缺 PyAV/FFmpeg，解码器恒返回空。不再谎报 video_mode/_got_key
            # （否则面板显示 HEVC·某某但永远「连接中…」），只记一次 error，等待 JPEG
            # 帧或用户处理。
            if not self._video_unavailable_warned:
                self._video_unavailable_warned = True
                log.error(
                    "频道[%s] 视频解码器不可用（缺 PyAV/FFmpeg），"
                    "无法解码 H.264/HEVC 流；请安装 pyav 依赖",
                    self.name)
            self.video_mode = False
            self._got_key = False
            return
        last_frame = None
        last_ts = 0
        # 第 105 条（B6）：批次进入时快照代数；主线程切源/重连会 +1，逐帧校验，
        # 一旦变化就整批丢弃（含尚未喂给解码器的旧源 NAL），避免脏帧与解码器反复重建。
        # getattr 兜底：部分测试替身只实现被断言到的接口。
        gen = getattr(self, "_gen", 0)
        for ts, codec, flags, nal in batch:
            if gen != getattr(self, "_gen", 0):
                log.debug("频道[%s] 解码批次作废（切源/重连），丢弃 %d 帧",
                          self.name, len(batch))
                return
            if codec != self.cur_codec:
                # 编码切换（H.264 <-> HEVC）：重建解码器并从关键帧重新开始
                with self._dec_lock():
                    self._decoder.set_codec(codec)
                self.cur_codec = codec
                self._got_key = False
                self._request_keyframe(sock)
            if getattr(self, "_resync", False) and not (flags & VIDEO_FLAG_KEY):
                continue   # net-017：追新模式丢弃中间 P 帧（参考链已断，等 IDR）
            if flags & VIDEO_FLAG_KEY:
                self._got_key = True
                self.video_mode = True
                self._resync = False   # net-017：关键帧到位，退出追新模式
            with self._dec_lock():
                t_dec = time.perf_counter()
                frames = self._decoder.decode(nal)
                self._note_decode_ms((time.perf_counter() - t_dec) * 1000.0)
            if getattr(self._decoder, "needs_keyframe", False):
                # B6（2026-09-11）：解码器内部已复位（缺参考帧/坏 NAL → flush_buffers），
                # 参考链被清空，但 _got_key 仍为 True——此后某个 P 帧若被解出（PyAV 在
                # 缺参考时并非总是失败）会跳过"仅关键帧后显示"门控，把脏帧直接贴到悬浮窗。
                # 这里作废门控并请求关键帧，等待下一个 IDR 重新起解。
                self._got_key = False
                try:
                    self._decoder.clear_needs_keyframe()
                except Exception:
                    pass
                self._request_keyframe(sock)
                frames = []
            if frames and self._got_key:
                # 仅在收到关键帧后显示：重连/编码切换后首个关键帧前的 P 帧可能对旧参考
                # 解码出脏画面，一律丢弃并请求关键帧。批次内逐帧喂解码器维持参考链，
                # 但只把最后一帧存为显示帧（显示最新画面，避免冗余重绘）。
                last_frame = frames[-1]
                last_ts = ts
            else:
                # 缺参考帧（未收到关键帧/丢关键帧/批次内有缺口）：请求关键帧快速恢复
                self._request_keyframe(sock)
        if last_frame is not None:
            self._store_frame(last_frame, last_ts)
            self._retry_delay = 0.0

    def _handle_ctrl(self, payload):
        """处理一条控制消息（pong/cap/peers/req_keyframe）；未知 action 忽略。"""
        try:
            msg = json.loads(payload)
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        action = msg.get("action")
        if action == Act.PONG:
            t = msg.get("t")
            if isinstance(t, int) and t > 0:
                # net-041：优先用本地单调钟配对（时钟回拨不再污染 RTT）；配对失败
                # （对端回了非本连接的旧 t）时退回墙钟差，保持旧行为可用。
                t0 = self._pop_ping_sent(t)
                if t0 is not None:
                    rtt_ms = (time.monotonic() - t0) * 1000.0
                else:
                    rtt_ms = (time.time_ns() - t) / 1_000_000.0
                if 0 < rtt_ms < 60_000:  # 过滤异常值（>60s 视为脏数据）
                    self.round_trip_ms = rtt_ms
        elif action == Act.CAP:
            if msg.get("multiview"):
                self.multiview = True
                self._cap_event.set()
                self._maybe_resume_share()
        elif action == Act.PEERS:
            rows = msg.get("peers")
            if isinstance(rows, list):
                with self.lock:
                    self.multiview = True
                    self.peers = [p for p in rows
                                  if isinstance(p, dict) and isinstance(p.get("id"), str)]
                # v2.0 · P1（小队房间）：`members` 是**可选扩展键**——旧共享端不带它，
                # 此时 `room_members` 保持 None，房间区显示"服务端未提供房间信息"。
                # **不能**把它显示成"房间里只有我"：那会让用户以为队友没上线。
                members = parse_room_members(msg)
                if members is not None:
                    with self.lock:
                        self.room_members = members
                        self.room_name = room_name_of(msg)
                self._cap_event.set()
                self._on_peers_updated()
                self._maybe_resume_share()
        elif action == Act.REQ_KEYFRAME:
            # host 转达（别的 viewer 正在观看本机共享）：请求上传器补关键帧
            self.request_keyframe()
        elif action == Act.SHARE_INVITE:
            # v2.0 · P1：有人请求我开共享。**由我决定开不开**——host 不替成员开，
            # 共享开关是本机设备的行为。收到后弹提示（不自动开）。
            self._on_share_invite(msg)
        elif action == Act.SHARE_DEMAND:
            # v2.0 · P3（按需共享）：host 告诉我"当前有没有人在看我的流"。
            # 没人看 → 暂停采集与编码（连接保持）；有人看 → 恢复。
            self._on_share_demand(msg)
        elif action == Act.WATCH_REJECT:
            # 第 9 条：host 拒绝切源（订阅自身/源已失效）。本地已提交的新源未生效，
            # 回落 local（host 永不拒绝 local），避免状态栏长期谎报「源:队友·X」。
            # 仅当被拒源仍等于当前 watch_source 时才回落，免得清掉更晚发起的切源。
            rej = msg.get("source")
            with self.lock:
                watching = self.watch_source
            if isinstance(rej, str) and rej == watching and watching != "local":
                log.info("频道[%s] host 拒绝观看源 %s（reason=%s），切回本地画面",
                         self.name, rej, msg.get("reason"))
                if self.switch_source("local"):
                    self._notify_share_error(
                        "无法观看该队友，频道[%s]已切回本地画面" % self.name)
        elif action == Act.FB_ADJUST:
            # net-051（v2.5）：共享端转达的调档依据——"某个观看端看这条流很卡"。
            self._on_feedback_adjust(msg)
        # 其余 action 忽略（旧 host 兼容已靠此：cap_probe 无响应即旧版）

    def effective_latency_ms(self):
        """展示用延迟：优先 RTT/2（应用层往返，跨机器时钟无关）；无 RTT 时回退 ts 差估算。"""
        if self.round_trip_ms > 0:
            return self.round_trip_ms / 2.0
        return self.latency_ms

    def _on_feedback_adjust(self, msg):
        """处理共享端转达的调档指令：把本端的上行码率降下来。

        方向：共享端收到"某个观看端看这条流很卡"的反馈后，判断该降的是**谁的**
        码率。MultiView 下本机可能只是在转发队友的画面，真正持有编码器的是队友
        那台机器——共享端会把指令发到那台机器去；本机收到时也一样照办（本机若
        正在共享，就调自己的上行码率；没在共享则无事可做）。

        报文里带的是**观感指标**而不是"降多少"：降多少由真正持有编码器的那一端
        自己算——只有它知道自己的当前码率与配置上下界，共享端并不掌握这些。
        """
        fb = parse_feedback(msg)
        if fb is None:
            return
        session = self._share
        if session is None:
            return   # 本机没在共享，无从调档
        try:
            changed = session.apply_feedback(fb)
        except Exception as e:
            log.warning("频道[%s] 按反馈调整上行码率失败: %s", self.name, e)
            return
        if changed:
            log.info("频道[%s] 按观看端反馈调整上行码率 → %d Kbps",
                     self.name, changed)

    def _authenticate(self, sock):
        """与服务端完成认证阶段：优先用已保存/缓存凭据自动登录，必要时弹框询问。"""
        attempts = 0
        while attempts < 3:
            attempts += 1
            user = self.username
            password = self._password
            if not user or not password:
                password = _dpapi_decrypt(self.auth.get("password_enc")) if self.auth else None
            if not user or not password:
                if self._anon_ok:
                    # 已确认准入关闭（匿名放行）：每次重连直接 probe，不弹框
                    action, user, password = Act.PROBE, "", ""
                elif not self._auth_probed:
                    # 首次无凭据时先发探测：服务端准入关闭会直接放行，
                    # 就不需要再弹登录框；服务端仍要求认证时下一轮再弹框。
                    self._auth_probed = True
                    action, user, password = Act.PROBE, "", ""
                else:
                    result = self._ask_credentials()
                    if result is None:
                        if getattr(self, "_cred_evicted", False):
                            # ui-024：请求被更新的请求顶掉 ≠ 用户取消——不设 30 秒
                            # 静默窗口，如实报原因并按重连节奏重试
                            self._cred_evicted = False
                            self.auth_msg = "登录请求被更新的请求替换，稍后自动重试"
                            self._retry_delay = 0.0
                            log.warning("频道[%s] 登录请求被更新的请求顶掉，"
                                        "不按用户取消处理（不设 30 秒静默）", self.name)
                            return False
                        if getattr(self, "_cred_timeout", False):
                            # ui-003：等待超时/被中断 ≠ 用户取消——不设冷却、不谎报
                            # "用户取消登录"，如实记账后按重连节奏重试
                            self._cred_timeout = False
                            self.auth_msg = "登录等待超时（120 秒），稍后自动重试"
                            self._retry_delay = 0.0
                            log.warning("频道[%s] 登录框等待超时（120 秒），"
                                        "不按用户取消处理（不设冷却）", self.name)
                            return False
                        self._prompt_blocked_until = time.monotonic() + 30
                        self.auth_msg = "用户取消登录"
                        return False
                    action, user, password = result
                    self.username = user
            else:
                action = Act.LOGIN
            try:
                if user:
                    self._last_auth_user = user   # 第 133 条：失败后预填用
                sock.settimeout(5.0)
                if action in (Act.LOGIN, Act.REGISTER) and self._chal_capable is None:
                    # D1 能力探测：先发一次 probe 读取服务端回包中的 proto（新版必带；
                    # 旧版无该字段 → False）。probe 若命中准入关闭会直接 ok=True，本轮即出结果。
                    send_msg(sock, {"action": Act.PROBE, "user": "", "pass": "",
                                    "proto": list(PROTOCOL_VERSION)})
                    probe = recv_msg(sock)
                    self._apply_probe_proto(probe)
                    proto = probe.get("proto")
                    if probe.get("ok"):
                        reply = probe
                    elif self._chal_capable:
                        reply = self._auth_via_challenge(sock, action, user, password)
                        # net-049：挑战应答的回包（CHAL / AUTH_RESULT）也带 proto，
                        # 每次连接都据此重新协商共享端的次版本。
                        self._refresh_host_proto(reply)
                    else:
                        # auth-003（2026-09-18）：不再回退到"明文口令过网"——中间人
                        # 剥掉 probe 的 proto 字段即可把新版观看端降级到旧直发路径，
                        # 明文口令连同账号被链路/隧道嗅探。服务端不支持挑战-应答
                        # （或探测被篡改）时明确拒绝并提示升级共享端。
                        self.auth_msg = ("共享端不支持安全登录（挑战-应答），"
                                         "为避免口令明文过网已拒绝；请更新共享端后重试")
                        log.warning("频道[%s] 服务端 proto=%r 无挑战-应答能力，"
                                    "已拒绝明文口令登录（auth-003）",
                                    self.name, proto)
                        return False
                elif action in (Act.LOGIN, Act.REGISTER) and self._chal_capable:
                    reply = self._auth_via_challenge(sock, action, user, password)
                    # net-049：**每次连接都重新协商**。旧实现只在首次 probe 时读
                    # `proto`，之后 `_chal_capable` 一旦置位就再也不读——共享端
                    # 换版本后观看端仍按旧次版本解帧（静默失同步）。挑战应答的
                    # CHAL 回包与 AUTH_RESULT 回包都带 proto，这里刷新一次。
                    self._refresh_host_proto(reply)
                elif action in (Act.LOGIN, Act.REGISTER):
                    # 能力缓存已判定服务端不支持挑战-应答（如上次探测后重连）——
                    # 同样拒绝明文口令（auth-003：不留降级路径）
                    self.auth_msg = ("共享端不支持安全登录（挑战-应答），"
                                     "为避免口令明文过网已拒绝；请更新共享端后重试")
                    log.warning("频道[%s] 服务端无挑战-应答能力（缓存），已拒绝明文口令登录",
                                self.name)
                    return False
                else:
                    send_msg(sock, {"action": action, "user": user, "pass": password,
                                    "proto": list(PROTOCOL_VERSION)})
                    reply = recv_msg(sock)
                    # net-046（2026-10-10）：本分支**只在 `action == Act.PROBE` 时可达**
                    # ——`_anon_ok` 已确认准入关闭的重连（1048）与首次无凭据探测
                    # （1053）是唯一两条落到 else 的路径，而这两条同样要在回包上定协商
                    # （host 的 `_auth_optional_phase` 回包是带 proto 的，
                    # host.py:2150-2152）。带凭据的 LOGIN/REGISTER 走不到这里：它们在
                    # `_chal_capable is None` 时经 1086 分支的探针（1092）完成协商，
                    # 已知能力时走 1109 的挑战-应答或 1111 的明确拒绝。
                    # 旧注释把这条分支说成"准入关闭部署的带凭据登录"，可达路径写反了。
                    self._apply_probe_proto(reply)
            except Exception as exc:
                self.auth_msg = "认证通信失败: %s" % exc
                log.warning("频道[%s] 认证通信失败: %s", self.name, exc)
                return False
            if reply.get("ok"):
                self._auth_probed = True
                if user:
                    self._password = password
                    enc = _dpapi_encrypt(password)
                    if enc is not None:
                        self.auth = {"username": user, "password_enc": enc}
                        try:
                            if self.owner is not None:
                                _save_channels_of(self.owner)()
                        except Exception as exc:  # 配置写失败不应中断视频流
                            log.warning("频道[%s] 凭据持久化失败: %s", self.name, exc)
                else:
                    # 无用户名即匿名放行（准入关闭）：记住以便重连直接 probe
                    self._anon_ok = True
                self.auth_msg = ""
                self._auth_error_text = ""
                log.info("频道[%s] 以用户 %s 登录成功", self.name, user or "匿名(准入关闭)")
                return True
            msg = reply.get("msg", "")
            # 第 29 条：host 现在要求登录（此前可能匿名放行过）。复位 _anon_ok 让下一轮
            # 真正弹框询问凭据，而不是无限发空 probe → "需要登录" → 重连（只能重启 viewer）。
            if msg == "需要登录":
                self._anon_ok = False
                self._auth_probed = True
                self.auth_msg = "需要登录"
                continue
            # 第 28 条：注册时用户名被占用并不代表已保存的登录凭据失效，绝不能据此清空
            # 凭据（原 bug：点“注册”输了个已占用的名字，该频道有效的登录凭据被抹掉）。
            if action == Act.REGISTER and msg == "用户名已存在":
                # 第 133 条：带原因重新弹框（而不是静默 30 秒），让用户能立刻改名重试
                self._auth_error_text = "注册失败：用户名已被占用，请换一个或改点「登录」"
                self.auth_msg = self._auth_error_text
                self._retry_delay = 0.0
                log.warning("频道[%s] 注册用户名已被占用：%s（稍后重新弹出登录框）", self.name, user)
                return False
            if action == Act.REGISTER and msg:
                # 第 131 条：服务端关闭了自助注册（bootstrap/closed 策略）或账户文件写不
                # 进去时，必须把原因显示出来并停止本轮重试；否则用户看到的只是"输完又弹
                # 框"，误以为是自己密码打错了。
                # 第 133 条：原因同时写进登录框（红字），并在约 1 秒后重新弹出，用户可直接
                # 改成「登录」用已有账户进去，不必等 30 秒冷却。
                self._auth_error_text = "注册失败：%s" % msg
                self.auth_msg = self._auth_error_text
                self._retry_delay = 0.0
                log.warning("频道[%s] 注册被拒绝：%s（稍后重新弹出登录框）", self.name, msg)
                return False
            if msg == "观看端版本过旧，请更新后重试":
                # D1：服务端只接受挑战-应答，本轮却走了旧直发路径（能力缓存失效的
                # 窄窗口，如服务端运行中改了配置）。复位缓存，重连后重新探测。
                self._chal_capable = None
                self._auth_error_text = msg
                self.auth_msg = msg
                self._retry_delay = 0.0
                log.warning("频道[%s] 服务端仅接受挑战-应答认证，已复位能力缓存", self.name)
                return False
            if msg in ("用户名或密码错误", "账号不存在"):
                # 第 133 条（2026-09-11）：**不再**在这里设置 30 秒弹框冷却。
                # 旧行为：凭据错误 → _prompt_blocked_until=+30 → 下一次重连
                # _ask_credentials 立刻返回 None（被当成"用户取消"）→ 登录框消失，而
                # 重连退避又逐次涨到 30 秒；用户输错一次后，长时间再也看不到登录页面，
                # 只会以为"根本没有登录入口"（本次用户报障正是此现象）。
                # 现在：清除失效凭据 → 把服务端原因带进登录框（红字）→ 复位重连退避，
                # 约 1 秒后重新弹框并预填上次的用户名，用户可立即重输。
                self._auth_error_text = "%s（用户名须与共享端账户完全一致，区分大小写）" % msg
                self.auth_msg = "认证失败：%s" % msg
                # 凭据失效（改密/账号删除等）：清除缓存，重连时重新询问，避免无限重试旧凭据
                self._password = None
                self.username = ""
                self._retry_delay = 0.0
                if self.auth:
                    self.auth = {}
                    try:
                        if self.owner is not None:
                            _save_channels_of(self.owner)()
                    except Exception:
                        pass
                log.warning("频道[%s] %s（已清除本地凭据，约 1 秒后重新弹出登录框）",
                            self.name, msg)
                return False
            # 其余情况（如服务端异常响应）继续循环，下一轮会弹框询问注册或登录
        return False

    def _auth_via_challenge(self, sock, action, user, password):
        """D1（实现方案 §10.1）：挑战-应答一轮往返，口令不过网。

        登录:   {login,user} → {chal,nonce,salt,iter} → {auth_proof,user,proof=HMAC(dk,nonce)}
        注册:   {register,user} → {chal,nonce,iter}（salt 由本端生成）
                → {reg_proof,user,salt,dk,proof}
        dk = pbkdf2_hmac-sha256(口令, salt, iter)，与服务端账户表存的是同一把密钥。
        返回服务端 auth_result 字典（失败时含 msg），交回 _authenticate 的既有分支处理。
        """
        send_msg(sock, {"action": action, "user": user, "pass": "",
                        "proto": list(PROTOCOL_VERSION)})
        sock.settimeout(10.0)  # 含本端 PBKDF2 十万次迭代（慢机可达数百毫秒）
        chal = recv_msg(sock)
        if not isinstance(chal, dict):
            return {"ok": False, "msg": "服务端响应异常"}
        # net-049（2026-10-24）：**每次连接都在这里重新协商**共享端的次版本。
        # CHAL 回包是这条路径上**最早**拿到共享端 proto 的地方（host 的
        # `_issue_challenge` 一直带 proto），比等 AUTH_RESULT 更早也更可靠——
        # 后者要等整个应答走完才有，且失败回包的 proto 未必带。
        #
        # 修的是什么：`_chal_capable` 是**跨连接持久缓存**，一旦置位，后续重连
        # 走挑战-应答分支就**不再读回包里的 proto**，于是 `_expect_seq` 与
        # `_host_minor` 永远停在第一次探测时的值。共享端换版本（或换地址、换机器）
        # 之后，观看端仍按旧次版本解帧——一条静默失同步。
        #
        # 只更新、不清空：字段缺失（1.5.0/1.6.0 的 CHAL 回包不一定带）时保留原值，
        # 绝不能因为"这次没带"就把已协商好的次版本抹成 None。
        self._refresh_host_proto(chal)
        if chal.get("action") != Act.CHAL:
            # 服务端直接拒绝（如账号不存在/版本过旧）：chal 本身就是 auth_result
            return chal
        try:
            nonce = b64d(chal.get("nonce") or "")
            iter_ = int(chal.get("iter") or PBKDF2_ITERATIONS)
        except (ValueError, TypeError, OverflowError, AttributeError):
            # auth-020（2026-09-20）：捕获口径漏两类——`{"iter": Infinity}` 是合法
            # JSON，`int(inf)` 抛 **OverflowError**；`{"nonce": 123}` 在 b64d 里
            # `123.encode` 抛 **AttributeError**（common.py:169）。两处都发生在
            # 真正调用 derive_dk **之前**，所以补在 derive_dk 的捕获上修不好本条。
            # 逃逸出去的后果：auth-002 精心准备的三条明确文案（iter 不符 / nonce
            # 过短 / salt 非 hex）全部被绕过，落到 `_authenticate` 的兜底变成
            # "认证通信失败"+ 无限重连。
            return {"ok": False, "msg": "挑战消息格式非法"}
        # auth-002（2026-09-18）：挑战参数由对端提供，使用前强校验——
        #  · iter 与本地常量不一致即判服务端异常拒登：防中间人回 {iter:1, salt:自选}
        #    得到"一次迭代"的离线口令爆破 oracle，或回超大 iter 让本端挂死；
        #  · nonce 必须非空且足够长：空 nonce 会让 proof 退化为常量 HMAC(dk,"")，
        #    可永久重放。
        if iter_ != PBKDF2_ITERATIONS:
            log.warning("频道[%s] 服务端挑战 iter=%r 与本地常量（%d）不一致，拒绝登录",
                        self.name, iter_, PBKDF2_ITERATIONS)
            return {"ok": False, "msg": "服务端挑战参数异常（iter），已拒绝登录"}
        if len(nonce) < 16:
            log.warning("频道[%s] 服务端挑战 nonce 过短（%d 字节），拒绝登录",
                        self.name, len(nonce))
            return {"ok": False, "msg": "服务端挑战参数异常（nonce），已拒绝登录"}
        if action == Act.REGISTER:
            salt = secrets.token_hex(16)  # 注册路径：服务端还没有该账户记录，salt 本端生成
        else:
            salt = chal.get("salt") or ""
        if not salt:
            return {"ok": False, "msg": "挑战消息缺少 salt"}
        if not _is_hex_str(salt, KDF_SALT_HEX_LEN):
            log.warning("频道[%s] 服务端挑战 salt 格式非法（%r），拒绝登录",
                        self.name, salt)
            return {"ok": False, "msg": "挑战消息格式非法（salt 须为 32 位十六进制）"}
        try:
            dk = derive_dk(password, salt, iter_)
        except ValueError:
            return {"ok": False, "msg": "挑战消息格式非法（salt 非十六进制）"}
        proof = b64e(challenge_mac(dk, nonce, user))   # auth-002：proof 绑定用户名
        if action == Act.REGISTER:
            reply_msg = {"action": Act.REG_PROOF, "user": user, "salt": salt,
                         "dk": dk.hex(), "proof": proof,
                         "proto": list(PROTOCOL_VERSION)}
        else:
            reply_msg = {"action": Act.AUTH_PROOF, "user": user, "proof": proof,
                         "proto": list(PROTOCOL_VERSION)}
        send_msg(sock, reply_msg)
        result = recv_msg(sock)
        if not isinstance(result, dict):
            return {"ok": False, "msg": "服务端响应异常"}
        return result

    def _abandon_cred_request(self, box, done):
        """放弃本次登录请求（ui-003，2026-09-18）：标记超时并置位 done。

        旧实现超时直接 `return None`，队列里的请求仍"待弹"——用户几小时后回来时
        主线程把它当成新请求再弹一个**幽灵登录框**（第 108/B15 的 `done.is_set()`
        判据依赖 done 置位，超时分支恰恰不置位）；调用方还把 None 当"用户取消"
        记 30 秒静默冷却，明明没人点过取消。
        """
        self._cred_timeout = True
        box["result"] = {"error": TimeoutError("登录等待超时，请求已作废")}
        done.set()

    def _ask_credentials(self):
        """请求主线程弹出登录/注册对话框；返回 ("login"|"register", user, password) 或 None。

        接收线程只把请求放入队列并等待结果；对话框由主线程（poll 回调）直接创建，
        与首启向导同款标准模态窗口。跨线程 root.after 派生的对话框在 Windows 上存在
        键盘输入无法到达的问题（焦点上下文与 Tk 内部状态不同步）。
        """
        # ui-011（2026-09-18）：冷却用单调钟——墙钟后跳（对时/NTP）会让
        # `time.time() < blocked_until` 长期为真，登录框"永久静默"
        if time.monotonic() < self._prompt_blocked_until:
            # 第 133 条：冷却必须留痕——原来这里静默 return None，用户与日志都无从知道
            # "登录框被压住了"，只能看到"没有登录页面"。
            log.info("频道[%s] 登录框处于冷却中（%.0f 秒后可再次弹出；上次为手动取消）",
                     self.name,
                     max(0.0, self._prompt_blocked_until - time.monotonic()))
            return None
        owner = self.owner
        if owner is None:
            return None
        # 等待 Tk root 创建且 mainloop 真正启动后再入队：接收线程在 __init__ 期间即可能
        # 到达此处（root 尚为 None）或处于首启向导 wait_window 期间（mainloop 未启动）。
        # 轮询等待而不是直接返回 None，可避免误入 30 秒冷却后狂重试。
        # C19（2026-09-11）：轮询改用 _stop_evt.wait(0.1)——原来 time.sleep(0.1) 不受
        # stop()/request_stop() 影响，删除频道后接收线程仍会在这里空转最长 60 秒。
        stop_evt = getattr(self, "_stop_evt", None)
        # auth-024（2026-09-24）：等待用**单调钟**——开机阶段系统时间向后校正会让
        # 墙钟 deadline 立即到期，for-else 直接返回 None，被当成"用户取消登录"并设
        # 30 秒静默冷却。同函数下方的队列等待已是累加式，仅这一处漏改。
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if not getattr(self, "_running", True):
                return None
            if stop_evt is not None and stop_evt.is_set():
                return None
            # v2.1（UI 迁至 PySide6）：改问端口的 ready 信号。旧实现在这里等
            # `owner.root` 非 None——那是 Tk 的窗口对象，Qt 侧没有对应物，
            # 而且"有没有控件"本就不该是"界面是否就绪"的判据。
            ready = getattr(owner, "mainloop_ready", None)
            if ready is None:
                # 兼容旧形态的假 owner（测试替身）：退回原判据
                ready = getattr(owner, "_mainloop_ready", None)
                if getattr(owner, "root", None) is None:
                    ready = None
            if ready is None or ready.is_set():
                break
            if stop_evt is not None:
                if stop_evt.wait(0.1):
                    return None
            else:
                time.sleep(0.1)
        else:
            return None
        # 第 93 条：结果走"每请求独立 box"，不再用频道上的共享 _cred_result 槽——
        # 超时返回后用户才提交时，结果只写进这个已被放弃的 box，绝不会串给下一次请求。
        box = {}
        done = threading.Event()
        #: ui-003（2026-09-18）：本次等待是否超时/被中断（而非用户取消）
        self._cred_timeout = False
        #: ui-024（2026-09-20）：本次等待是否被"更新的登录请求"从队列里淘汰
        self._cred_evicted = False
        # 第 108 条（B15）：队列限长——接收线程 done.wait(120) 超时后会重连并再次入队，
        # 用户几小时后回来关掉第一个框，主线程会接着弹出积压的第二、第三个"幽灵登录框"。
        # 超过 4 个就丢掉最旧的。
        #
        # A3（2026-09-11）：淘汰**必须唤醒被淘汰的等待者**。原实现只 get_nowait 丢掉最旧
        # 请求，其 done 永远不会被置位（主线程也从队列里取不到它了），该频道的接收线程只能
        # 空等满 120 秒——多频道（≥5）同时登录时必现"某个频道一直连不上，过两分钟自己好了"。
        cred_requests = _cred_queue_of(owner)
        try:
            while cred_requests.qsize() >= 4:
                old_ch, old_done, old_box = cred_requests.get_nowait()
                old_box["result"] = {"error": RuntimeError("登录请求被更新的请求替换")}
                old_done.set()
        except queue.Empty:
            pass
        cred_requests.put((self, done, box))
        # 第 133 条：弹出动作必须留痕（用户报"没有登录页面"时，日志要能直接回答"弹没弹"）
        _last_user = getattr(self, "_last_auth_user", "") or ""
        log.info("频道[%s] 需要账户（服务端要求登录），已弹出登录框%s",
                 self.name, ("；上次尝试：%s" % _last_user) if _last_user else "")
        # A3：等待必须可被打断——done.wait(120) 不受 _running/_stop_evt 影响时，删除一个
        # 正在等登录的频道会让 channel-recv 线程与其 socket 残留最长 120 秒（B13 已把退避
        # 等待改成可中断 Event.wait，这条路径漏了）。这里改成 0.5 秒一轮的可中断等待。
        waited = 0.0
        while not done.is_set():
            if done.wait(0.5):
                break
            if stop_evt is not None and stop_evt.is_set():
                self._abandon_cred_request(box, done)
                return None
            if not getattr(self, "_running", True):
                self._abandon_cred_request(box, done)
                return None
            waited += 0.5
            if waited >= 120.0:
                self._abandon_cred_request(box, done)
                return None
        result = box.get("result")
        if isinstance(result, dict) and "error" in result:
            # ui-024（2026-09-20）：被"更新的登录请求"从队列里淘汰 ≠ 用户取消。
            # 旧实现在这里只 return None，`_cred_timeout` 保持 False，于是
            # `_authenticate` 走"用户取消"分支：给这个从未被用户取消的频道设了
            # `_prompt_blocked_until = +30s`（无辜频道半分钟不再弹框），
            # 并把真因连日志一起写成"用户取消登录"。
            self._cred_evicted = True
            return None
        if result is None or "value" not in result:
            return None
        return result.get("value")

    def _store_frame(self, frame, ts_us):
        """缓存最新帧并刷新 1 秒滑动窗口 fps 与端到端延迟（最近 5 帧滑动平均）。

        仅对解码成功的有效帧调用；无效帧/解码失败不计入延迟统计。
        """
        now = time.monotonic()
        latency_us = time.time_ns() // 1000 - ts_us
        # 端到端估算延迟 = 到达时刻（微秒）− 采集时间戳（时钟近似同步假设）。
        # 时钟不同步时会出现异常值：负数与超过 10 秒的值一律丢弃（不进入统计），
        # 避免跨机器时钟偏差导致面板/悬浮窗显示巨大的虚假延迟
        fresh = 0 <= latency_us <= 10_000_000
        # ui-023（2026-09-20）：两个统计列表的**裁剪**旧实现写在 self.lock 之外
        # （`while self._fps_times and self._fps_times[0] <= cutoff: pop(0)`、
        # `if len(self._latency_samples) > 5: pop(0)`），而 ui-010 新增的
        # `_reset_stats_locked()` 在主线程 switch_source 持锁时 clear() 同样两个列表。
        # 判空与 pop 之间被 clear → IndexError: pop from empty list，沿 message_pump
        # 冒到 _receiver_loop 的 except，被误判为断线并整条重连（画面闪断）。
        # 真正的跨线程点是 viewer.py 的 `_handle_ctrl`（收到队友离线时切回 local）
        # 与 host 转达路径，它们与 _store_frame 分属两线程。
        # 现在列表的增删清全部收进同一把锁；纯计算留在锁外。
        with self.lock:
            self._fps_times.append(now)
            cutoff = now - 1.0
            while self._fps_times and self._fps_times[0] <= cutoff:
                self._fps_times.pop(0)
            if fresh:
                self._latency_samples.append(latency_us)
                if len(self._latency_samples) > 5:
                    self._latency_samples.pop(0)
            self.frame_serial += 1
            self.last_frame = frame
            self.fps = float(len(self._fps_times))
            if self._latency_samples:
                self.latency_ms = (
                    sum(self._latency_samples) / len(self._latency_samples) / 1000.0
                )
            else:
                self.latency_ms = 0.0
            if fresh:
                self._latency_ring.append((now, latency_us))

    def latency_percentiles(self):
        """E4（§11.4）：30 秒窗口的 (p50_ms, p95_ms, 样本数)；最长 5 秒重算一次。

        样本为墙钟 ts 差，跨机时钟偏差会整体平移绝对值——消费侧（面板/悬浮窗/
        诊断报告）以相对趋势为主，另给 RTT/2 参考（effective_latency_ms）。
        样本不足 10 个时 p50/p95 记 0（视作"暂无"），避免个别抖动霸榜。
        """
        with self.lock:
            cache = self._p_stats_cache
            now = time.monotonic()
            if cache is not None and now - cache[0] < 5.0:
                return cache[1], cache[2], cache[3]
            vals = sorted(v for t, v in self._latency_ring if now - t <= 30.0)
            n = len(vals)
            if n < 10:
                p50 = p95 = 0.0
            else:
                def _pct(p):
                    idx = min(n - 1, max(0, int(math.ceil(p * n / 100.0)) - 1))
                    return vals[idx] / 1000.0
                p50 = _pct(50)
                p95 = _pct(95)
            self._p_stats_cache = (now, p50, p95, n)
            return p50, p95, n

    def _note_no_media(self):
        """超过 1 秒未收到画面帧：按当前时刻衰减 fps 显示（第 12 条）。

        fps 仅在 _store_frame 里重算，断流后窗口里的旧时间戳不会被剪掉，
        导致死频道仍显示 30fps。这里主动剪枝并把 fps 归零，使「画面静止」
        与「对方已死」在帧率显示上可区分。"""
        now = time.monotonic()
        with self.lock:
            cutoff = now - 1.0
            while self._fps_times and self._fps_times[0] <= cutoff:
                self._fps_times.pop(0)
            self.fps = float(len(self._fps_times))

    def _reset_stats(self):
        """清空帧率/延迟样本（ui-010，2026-09-18）。

        切源/断线重连时旧样本必须作废：`_fps_times` 混入两条路径会虚报（新旧源
        各半 → fps 近 2 倍），`_latency_samples`/`_latency_ring` 混入两个源/两条
        路径的 P50/P95 不再代表当前链路。属性访问走 getattr——测试常经 __new__
        构造 Channel，未必跑过 __init__。

        调用方已持 `self.lock` 时必须走 `_reset_stats_locked()`——`threading.Lock`
        不可重入（switch_source 内部即持锁调用）。
        """
        with self.lock:
            self._reset_stats_locked()

    def _reset_stats_locked(self):
        """`_reset_stats` 的锁内实现体（调用方持 self.lock）。"""
        # net-034/035：积压基线是"本端钟 − 对端钟"的观测最小值，切源/重连后对端可能
        # 换人（钟差完全不同），必须作废，否则新源一上来就被判成积压。
        self._lag_base_d = None
        # ui-027（2026-09-20）：`round_trip_ms` 旧实现漏清——第 12 条"断流后数值锁存"
        # 修了 fps 半边、漏了 RTT 半边，而 effective_latency_ms() 优先取 RTT/2，
        # 共享端关闭后 pong 不再到达，断开态会持续显示上一条连接的 RTT。
        self.round_trip_ms = 0.0
        for name in ("_fps_times", "_latency_samples"):
            seq = getattr(self, name, None)
            if seq is not None:
                try:
                    seq.clear()
                except Exception:
                    pass
        ring = getattr(self, "_latency_ring", None)
        if ring is not None:
            try:
                ring.clear()
            except Exception:
                pass
        self._p_stats_cache = None
        self.latency_ms = 0.0
        self.fps = 0.0
        # net-051（v2.5）：反馈统计随切源/重连一并作废——新链路的积压量、丢帧率、
        # 解码耗时与旧链路无关，混在一起会让共享端拿到一个不属于当前源的数。
        self._fb_backlog_ms = 0.0
        self._fb_decode_ms = 0.0
        self._fb_decode_avg_ms = 0.0
        self._fb_gaps = 0
        self._fb_frames_seen = 0
        self._fb_drop_pct = 0.0
        self._fb_src_fps = 0.0
        samples = getattr(self, "_src_ts_samples", None)
        if samples is not None:
            try:
                samples.clear()
            except Exception:
                pass

    # ---------- MultiView：共享开关 / 观看源切换 ----------

    def request_keyframe(self):
        """供接收线程响应 host 转达的 req_keyframe：提示上传器补关键帧。

        第 106 条（B7）：**不取 _share_lock**。本方法跑在接收线程的控制消息路径上，
        而停止共享/恢复共享会持该锁做 join（最多 2 秒）；被挡在锁上期间接收线程不
        select/recv，socket 缓冲积压，锁一释放就一口气解几十帧——用户感知是"点一下
        共享，画面卡 2 秒然后跳帧"。`_share` 只做整体替换，无锁读引用是安全的。
        """
        session = self._share
        if session is not None:
            session.request_keyframe()

    def request_share(self, target):
        """向 host 请求某个成员开启共享（v2.0 · P1）。返回是否发出。

        走 `_send_ctrl_async`（fire-and-forget）：这是**请求**而不是状态变更，
        等回执没有意义（旧 host 连这个 action 都不认识）。同步发会在主线程里
        阻塞最多 2 秒——正是 ui-009 当初要治的毛病。
        """
        if not isinstance(target, str) or not target.startswith("peer:"):
            return False
        return self._send_ctrl_async({"action": Act.SHARE_REQUEST, "target": target})

    def _on_share_invite(self, msg):
        """收到"请开共享"的请求（v2.0 · P1）：弹提示，由本机用户决定。

        **不自动开共享**：共享开关是本机设备上的行为，收到网络消息就自动开
        等于让任何房间里的人都能让本机开始采集屏幕。必须由用户点确认。

        提示走 owner 的 UI（跨线程 → root.after）；owner 不在时只记日志。
        """
        requester = msg.get("from")
        if not isinstance(requester, str):
            requester = "有人"
        requester = requester.strip()[:64] or "有人"
        log.info("频道[%s] 收到 %s 的开共享请求，等待本机确认", self.name, requester)
        owner = self.owner
        if owner is None:
            return

        def _ask():
            try:
                _ask_share_of(owner)(self, requester)
            except Exception:
                log.warning("显示开共享请求提示失败", exc_info=True)

        _post_ui_of(owner)(_ask)

    def _on_share_demand(self, msg):
        """收到"当前有没有人在看我的流"（v2.0 · P3）：据此暂停/恢复上传。

        **不在这条路径上改 `share_enabled`**——那会让人以为"共享已关闭"，
        而实际只是"暂时没人看"。共享开关仍由用户控制。
        """
        active = msg.get("active")
        if not isinstance(active, bool):
            return
        session = self._share
        if session is None:
            return
        try:
            session.set_demand(active)
        except Exception:
            log.warning("频道[%s] 设置按需共享状态失败", self.name, exc_info=True)
            return
        log.info("频道[%s] 按需共享：%s", self.name,
                 "恢复上传（有人在看）" if active else "暂停上传（暂无订阅者）")

    def set_share(self, on):
        """开/关本频道屏幕共享。返回 (ok, 提示)；开时校验对方能力（cap 确认）。

        第 106 条（B7）：`_share_lock` 只保护"状态提交"，所有可能阻塞的操作
        （`_cap_event.wait(2.0)`、`_stop_share` 的 join、`_send_locked`）都放到锁外。
        否则接收线程处理 cap/peers（`_maybe_resume_share`）时会等在锁上最长 2 秒
        不读 socket。
        """
        if not on:
            with self._share_lock:
                self.share_enabled = False
            self._stop_share()          # 锁外 join（最多 2 秒）
            # 通知 host 注销本成员的共享登记（连接保留）：host 广播 roster，
            # 其他观看端据此从源列表移除本端并回落 local
            # ui-009：UNSHARE 不需要回执，异步发送（主线程不得同步等 5 秒超时）
            self._send_ctrl_async({"action": Act.UNSHARE})
            log.info("频道[%s] 共享已关闭", self.name)
            return True, ""
        with self._share_lock:
            if self.share_enabled and self._share is not None and self._share.alive:
                return True, ""
        if not self.multiview:
            # 能力尚未确认：cap_probe 已随连接发出，等 cap/peers（≤2s）
            if not self._cap_event.wait(2.0):
                return False, "对方不支持共享上传（旧版服务端或无响应）"
        if self.status != "receiving":
            return False, "频道未连接，无法开启共享"
        with self._share_lock:
            self.share_enabled = True
            ok, err = self._start_share()
            if not ok:
                self.share_enabled = False
        return ok, err

    def switch_source(self, source):
        """切换观看源："local" 或 peers 中的 "peer:<n>"。成功返回 True。

        第 9 条：保持「先提交本地状态、再发包」的顺序——本地解码器/_got_key 必须在
        host 开始转发新源帧前就绪，否则接收线程会对未重建的解码器喂新源数据。但发包
        失败必须回滚 watch_source，否则它停在未生效的新源、状态栏谎报「源:队友·X」，
        而 host 仍在转发原源（local）画面。
        """
        with self.lock:
            valid_ids = [p.get("id") for p in self.peers]
        if source != "local" and source not in valid_ids:
            log.warning("频道[%s] 源 %r 不在可用列表，拒绝切换", self.name, source)
            return False
        with self.lock:
            if self.watch_source == source:
                return True
            prev_source = self.watch_source  # 第 9 条：发包失败时回滚到此源
            self.watch_source = source
            # 重置解码参考状态：新源从关键帧开始（host 门控 + 本地 _got_key 双保险）
            self._got_key = False
            self.video_mode = False
            self.cur_codec = CODEC_H264
            # 第 116 条（C6）：切源复用解码上下文 + flush，不再 new VideoDecoder
            # （原先从 HEVC 源切回 H.264 时靠重建切换编码器；现走 set_codec）。
            # 持 _dec_lock：防止与接收线程 decode 并发 close 上下文。
            with self._dec_lock():
                self._decoder.set_codec(CODEC_H264)
                self._decoder.reset()
            self.last_frame = None
            # 第 105 条（B6）：切源同时作废在途解码批次——接收线程可能正拿着旧源的
            # NAL 循环，不校验会把旧源帧喂进刚建好的解码器、或把旧源画面贴到新源
            # 标签下（并反复重建解码器）。
            self._gen = getattr(self, "_gen", 0) + 1
            # 第 8 条：清 last_frame 的同时递增 frame_serial，强制 poll 重绘，
            # 否则「有无新帧」判据认为没变化，画面会停留在上一个人至少一个 GOP。
            self.frame_serial += 1
            # ui-010：切源后旧源的帧率/延迟样本立即作废（避免混入两个源的统计）；
            # 此处已持 self.lock，必须走 *_locked 版本（Lock 不可重入）
            self._reset_stats_locked()
            # net-045：切源同样是**序号空间换了一个**——host 的 local_seq 每进程从 1
            # 起（host.py:3550），而每个 peer 的 share.py 各持独立 SeqCounter，也从 1
            # 起但已随其共享时长增长。跳序基线不清的话，从 local(seq≈50) 切到已共享
            # 很久的 peer(seq≈200001) 时 delta=199951，`_note_video_seq` 会凭空记
            # 199950 帧丢失。与 `_invalidate_media` 同一不变式，那边只覆盖了换连接。
            # R8-UI-02：告警标志同样复位，新源才可以重新报缺口。
            self._last_video_seq = None
            self._video_seq_gaps = 0
            self._gap_warned = False
            self._resync = False
        sock = self._active_sock
        if sock is None:
            self._revert_source(prev_source)  # 第 9 条：未发包，回滚避免谎报
            return False
        try:
            # 第 100 条：有界发送；超时抛 socket.timeout（OSError 子类）→ 回滚
            # ui-009：本方法由 Tk 主线程调用（源列表/热键），超时从 5s 收紧到 1.2s
            # ——对端停读时界面最多卡 1.2s，失败仍走既有的回滚分支
            self._send_locked(sock, {"action": Act.WATCH, "source": source},
                              timeout=1.2)
        except (OSError, ValueError):
            self._revert_source(prev_source)  # 第 9 条：发包失败，回滚避免谎报
            return False
        if source == "local":
            # ui-025（2026-09-20）：WATCH 与 REQ_KEYFRAME 旧写法在同一个 try 内，
            # 于是"第一条已成功（host 真的切源了）、第二条超时"会去回滚本地
            # watch_source 却不补发 WATCH —— host 持续转发新源、状态栏显示旧源，
            # 用户再点回该源又被 `watch_source == source` 短路、不发包，
            # 错位只能等一次断线重连才收敛。关键帧请求是**尽力而为**的加速手段，
            # 失败不该推翻已经生效的订阅；这里把两次发包的失败处理分开。
            try:
                self._send_locked(sock, {"action": Act.REQ_KEYFRAME, "t": time.time_ns()},
                                  timeout=1.2)
            except (OSError, ValueError) as e:
                log.info("频道[%s] 已切到 %s，但关键帧请求未送达（%s）——"
                         "等该源下一个关键帧起解，不因此回滚订阅",
                         self.name, source, e)
        log.info("频道[%s] 观看源切换为 %s", self.name, source)
        return True

    def _revert_source(self, prev_source):
        """第 9 条：切源发包失败后把 watch_source 回滚到原源，避免状态栏谎报。

        只回滚 watch_source（状态栏「源:…」正是读它）；提交时已做的解码门控重置
        （_got_key=False、重建解码器、清 last_frame）保持不变即可——发包失败意味着
        连接已断（sock 为 None 或 sendall 抛 OSError），此刻并无画面流到达，悬浮窗
        显示空帧才是诚实状态；连接恢复后由原源下一个关键帧重新起解、自然重绘。
        """
        with self.lock:
            self.watch_source = prev_source
        log.info("频道[%s] 切源失败，已回滚到原源 %s", self.name, prev_source)

    def _start_share(self):
        """创建并启动上传会话（须持 _share_lock）。返回 (ok, err)。"""
        sock = self._active_sock
        if sock is None:
            return False, "频道未连接"
        if self._share is not None:
            try:
                if self._share.alive:
                    return True, ""
            except Exception:
                pass
            # ui-013（2026-09-18）：旧会话的清理（stop() 内含 join 最长 2 秒）不得
            # 在持 _share_lock 的调用路径上做——交给后台线程（第 106 条同款要求）；
            # 本方法调用方持锁，若在此 join，接收线程处理 cap/peers 会等锁不读 socket。
            old, self._share = self._share, None

            def _cleanup(session=old):
                try:
                    session.stop()
                except Exception:
                    pass

            threading.Thread(target=_cleanup, name="share-cleanup",
                             daemon=True).start()
        try:
            cfg = self.owner.cfg if self.owner is not None else {}
            session = share_mod.ScreenShareSession(
                sock, self._tx_lock, cfg, self.name)
            session.start()
        except Exception as e:
            log.warning("频道[%s] 共享启动失败: %s", self.name, e)
            return False, "共享启动失败: %s" % e
        self._share = session
        log.info("频道[%s] 已开始共享本机屏幕", self.name)
        return True, ""

    def _stop_share(self):
        """停止并清空共享会话（可在任意线程调用，第 106 条 / B7）。

        锁内只做"取走引用"，`session.stop()`（join 最多 2 秒）放到锁外执行——
        否则接收线程的 `request_keyframe`/`_maybe_resume_share` 会在锁上等满 2 秒
        不读 socket，表现为卡顿后突发解码。
        """
        with self._share_lock:
            session = self._share
            self._share = None
        if session is not None:
            try:
                session.stop()
            except Exception:
                pass

    def _maybe_resume_share(self):
        """cap/peers 确认后：若共享开关仍开且无会话则启动（重连/新连接自动恢复）。"""
        with self._share_lock:
            if not self.share_enabled:
                return
            if self._share is not None and self._share.alive:
                return  # 会话仍活着，无需恢复
            if not self.multiview:
                return
            ok, err = self._start_share()
            if not ok:
                self.share_enabled = False
                self._notify_share_error(err)

    def _share_sync_after_connect(self, sock):
        """连接后 2 秒能力确认兜底：cap 未达视为旧 host，自动关共享并提示一次。"""
        # 第 61 条：stop()/request_stop() 置 _running=False 后，即便定时器未及时 cancel
        # 也必须作废，绝不在 teardown 之后新開上传会话。
        if not self._running or self._active_sock is not sock:
            return  # 已停止/已重连/断开：旧定时器作废
        with self._share_lock:
            if not self.share_enabled:
                return
            if self.multiview:
                ok, err = self._start_share()
                if not ok:
                    self.share_enabled = False
                    self._notify_share_error(err)
                return
            self.share_enabled = False
            log.info("频道[%s] 对方不支持共享上传，已自动关闭共享", self.name)
        self._notify_share_error("对方不支持共享上传（旧版服务端），共享已自动关闭")

    def check_share_alive(self):
        """B8（2026-09-11）：共享会话自行终止时，本端 UI 与对端 host 都必须收到通知。

        原来 `ScreenShareSession` 的线程可能因采集后端不可用 / 连环编码失败 / 未预期异常
        而终止，**连接仍然健在**：
          - 对端 host 不知道 → `share_id` 仍是 `peer:N`，该成员继续挂在所有观众端的
            「画面源」列表里（"幽灵源"：选中后永远收不到帧，停在最后一帧或全黑）；
          - 本端也不知道 → `Channel.share_enabled` 仍为 True，面板按钮仍显示「停止共享」，
            用户以为自己在共享。
        本方法由主线程 poll 周期调用（见 `ViewerApp._check_share_sessions`），发现会话已死
        即：关开关 → 清理会话 → 若连接仍在补发一次 unshare → 状态栏提示原因。
        """
        with self._share_lock:
            if not self.share_enabled or self._share is None:
                return
            session = self._share
        try:
            if session.alive:
                return
        except Exception:
            return
        reason = getattr(session, "exit_reason", None) or "上传会话已结束"
        with self._share_lock:
            self.share_enabled = False
        self._stop_share()
        # ui-009：本方法由主线程 poll 调用，UNSHARE 异步发送
        self._send_ctrl_async({"action": Act.UNSHARE})
        log.warning("频道[%s] 共享已停止：%s", self.name, reason)
        self._notify_share_error("共享已停止：%s" % reason)

    def _notify_share_error(self, text):
        """把共享错误提示调度到主线程状态栏（Owner 在且存活时）。"""
        name = self.name
        owner = self.owner
        if owner is None:
            return

        def _show():
            try:
                _panel_status_of(owner)("频道[%s] %s" % (name, text), error=True)
            except Exception:
                pass

        _post_ui_of(owner)(_show)

    def _on_peers_updated(self):
        """peers 更新（接收线程）：观看的 peer 已离线则自动回落 local；通知 owner。"""
        with self.lock:
            watching = self.watch_source
            ids = [p.get("id") for p in self.peers]
        if watching != "local" and watching not in ids:
            log.info("频道[%s] 观看源 %s 已离线，自动切回本地画面", self.name, watching)
            self.switch_source("local")
            self._notify_share_error("队友已离线，频道[%s]已切回本地画面" % self.name)
        self._notify_owner_peers()

    def _notify_owner_peers(self):
        """通知 owner 刷新面板源列表（跨线程经 root.after）。"""
        owner = self.owner
        if owner is None:
            return

        def _refresh():
            try:
                _on_peers_changed_of(owner)()
            except Exception:
                pass

        _post_ui_of(owner)(_refresh)

    def request_stop(self):
        """第 60 条：非阻塞地请求停止——置接收线程标志 + 给共享会话发停止信号，但不 join。

        退出时先对所有频道 request_stop（各上传线程并发收尾），再逐个 stop（此时 join
        基本即刻返回），把 N 个共享频道的 2N 秒串行冻结压到约 2 秒。
        """
        self._running = False
        # 第 108 条（B13）：打断退避等待，线程立即回收（getattr 兼容测试替身）
        stop_evt = getattr(self, "_stop_evt", None)
        if stop_evt is not None:
            stop_evt.set()
        with self._share_lock:
            if self._share is not None:
                self._share.signal_stop()

    def stop(self):
        """停止接收线程与共享上传（daemon 线程，无需 join）。"""
        self._running = False
        stop_evt = getattr(self, "_stop_evt", None)
        if stop_evt is not None:
            stop_evt.set()   # 第 108 条（B13）：打断退避等待
        # A3（2026-09-11）：唤醒仍在等登录框的接收线程——stop() 之前无法打断
        # _ask_credentials 的等待，删除频道后线程与其 socket 会残留最长 120 秒。
        self._wake_pending_credentials("频道已停止")
        # 第 61 条：cancel 能力确认兜底定时器并清 _active_sock，杜绝退出后定时器触发
        # _share_sync_after_connect → _start_share 在 teardown 期间新開上传会话。
        if self._share_sync_timer is not None:
            self._share_sync_timer.cancel()
            self._share_sync_timer = None
        self._active_sock = None
        self._stop_share()

    def _wake_pending_credentials(self, reason):
        """A3：把本频道在等登录框的请求就地置位，让接收线程立即可返回。

        队列元素为 (channel, done, box)；只动属于本频道的项，其他频道的等待不受影响。
        """
        owner = getattr(self, "owner", None)
        q = getattr(owner, "_cred_requests", None) if owner is not None else None
        if q is None:
            return
        try:
            with q.mutex:
                for ch, done, box in list(q.queue):
                    if ch is self:
                        box["result"] = {"error": RuntimeError(reason)}
                        done.set()
        except Exception:
            pass


class ViewerApp:
    """观看端应用：多频道接收 + Qt 悬浮窗 + 控制台面板 + 全局热键。"""

    #: 类级默认：`windows` 是 Qt 装配对象（悬浮窗 + 面板 + 信号接线）。
    #:
    #: 为什么在类上也声明一次：多份测试用 `ViewerApp.__new__` 造实例（绕开建窗与
    #: 接收线程），只注入被测方法需要的那几个属性。GUI 方法里 `self.windows` 是
    #: **是否已装配界面**的判据，缺这个属性会抛 AttributeError——而它们测的是业务
    #: 语义（去抖落盘、宽度夹紧、状态行缓存），不该因为"没有窗口"而失败。
    #: 类级 None 让 `if self.windows is not None` 在未装配时天然走空分支。
    windows = None
    #: 同上：控制台面板。多份测试用 `__new__` 造实例后直接调面板相关业务方法
    #: （如 `_set_update_hint`），缺这个属性会抛 AttributeError。
    panel = None

    def __init__(self, cfg, addr_override=None):
        self.cfg = cfg
        viewer_cfg = cfg["viewer"]
        # 第 100 条：显示宽度/透明度来自配置，手改成 0/负数/字符串时不应让每帧
        # resize 抛异常被吞成"永久占位文字"。这里与 set_display_width 同口径夹紧。
        self.display_width = safe_int(viewer_cfg.get("display_width", 480), 480,
                                      WIDTH_MIN, WIDTH_MAX)
        self.alpha = safe_float(viewer_cfg.get("alpha", 0.9), 0.9, ALPHA_MIN, ALPHA_MAX)
        self.click_through = bool(viewer_cfg.get("click_through", True))
        self.panel_topmost = bool(viewer_cfg.get("panel_topmost", True))

        # ---- 第 100 条：先把接收线程依赖的全部状态建好，再创建频道 ----
        # Channel.__init__ 末尾就启动接收线程，而 _receiver_loop 会读 owner._mainloop_ready
        # （等界面就绪再连接）与 owner.running/_cred_requests。旧顺序把这些属性放在频道
        # 列表之后 24 行创建，getattr(..., None) 拿到 None 就把"等待界面就绪"整个跳过
        # （实测 200/200 次子线程都先于父线程到达该行）→ 首启向导期间就连接，服务端
        # auth_timeout 到点即断，用户"明明输对了却登录失败"。
        self.running = True
        self.has_frame = False
        self._last_text = None
        self._photo = None
        self._last_frame_serial = -1
        self._last_channel_idx = -1
        self._last_channel_status = None  # ui-002：poll 判据含状态维度
        # A4 §3.2：poll 空闲退避的当前间隔（毫秒）。收到新帧或任何"需要灵敏响应"
        # 的状态即重置 15；仅在已连上（receiving）且画面静止时沿 15→33→50 退避。
        self._poll_idle_ms = 15
        # 第 98 条：绘制路径缓存——位置只取决于窗口尺寸（=照片尺寸），尺寸未变时跳过
        # 每帧的 update_idletasks + winfo 查询 + geometry 下发；状态文本未变时跳过 reconfigure。
        self._last_pos_size = None    # 上次定位所用的 (display_width, new_h)
        self._last_status_text = None  # 上次写入状态叠加的文本
        # ui-012：绘制失败计数与最近一次告警时刻（限流用）
        self._draw_fails = 0
        self._draw_fail_warn_at = 0.0
        self.drag_offset = None
        self._drag_start_root = None
        self.user_moved = False
        self._mainloop_ready = threading.Event()  # mainloop 真正启动后置位，供接收线程安全调度 UI
        self._cred_requests = queue.Queue()  # 认证对话框请求队列（接收线程入队，主线程 poll 处理）
        # 第 108 条（B14）：工作线程 → 主线程的 UI 回调队列。原来直接 root.after(0, fn)，
        # running 判断与调用之间存在窗口：quit() 销毁 Tcl 解释器后仍可能向其投递命令
        # （解释器层崩溃/挂起，except 兜不住）。改为只入队，由 15ms 的 poll 排空。
        self._ui_queue = queue.SimpleQueue()
        self._cred_busy = False  # 第 93 条：认证对话框互斥标志，强制"每次只一个"，杜绝 wait_window 嵌套期间再叠一个
        self._channels_lock = threading.RLock()  # 保护频道列表与配置持久化（接收线程也会写凭据）
        self.root = None
        # v2.1：界面全部换成 Qt。`windows` 是 `ui.viewer.app.ViewerWindows`
        # （悬浮窗 + 控制台面板 + 信号接线），`overflow` 之外的一切不再有 Tk 控件。
        # 保留 `root/menu/panel` 等旧名是因为 `Channel` 与测试按名取用，语义变为
        # "装配对象上的对应物"（见 `_build_ui` / `_build_panel`）。
        self.windows = None
        self.label = None
        self.status_overlay = None  # 悬浮窗帧率/延迟状态叠加（QLabel）
        self.menu = None
        self.hwnd = None
        self.panel = None
        self._qt_app = None
        self._poller = None
        self._save_timer = None
        self._float_left = None       # 悬浮窗当前左缘（面板让位定位用）
        self._panel_user_moved = False
        # B4（实现方案 §6）：更新提示后缀，拼在面板底部状态标签的默认文本后
        # 第 9 轮：提示里带 release 页面地址，由 _on_update_click 打开浏览器
        self._update_hint = ""
        self._update_url = None
        self._share_toggle_busy = False  # 第 60 条：共享开关异步执行期间的重入护栏
        self._save_after_id = None  # 第 64 条：去抖落盘标记（有未写出的 viewer 配置）
        self._status_timer = None   # 底部状态栏的恢复定时器（QTimer）
        self._room_selected_mid = None  # 房间区当前选中的成员 id（「请求共享」用）
        self._share_alive_check_at = 0.0  # B8：共享会话存活巡检的节流时刻
        # 全局热键状态（注册结果供面板提示/失败上屏；tid 供退出时 PostThreadMessage 唤醒）
        self._hotkey_tid = None
        self._hotkey_registered = set()
        self._hotkey_failed = []
        self._hint_label = None
        self._hotkey_notice_synced = False
        self.channels = []
        self.active_idx = 0

        # 频道列表：为空时回退到 server_addr 生成默认单频道（向后兼容）
        # 第 106 条（B16）：先规范化——手改成字符串/对象时旧实现会遍历字符并调 .get，
        # 抛 AttributeError 让 ViewerApp 构造失败（启动直接弹错误框）。
        channel_items = _normalize_channel_items(viewer_cfg)
        self.channels = [
            Channel(
                item.get("name") or ("频道%d" % (i + 1)),
                item.get("addr", ""),
                auth=item.get("auth") if isinstance(item.get("auth"), dict) else None,
                owner=self,
            )
            for i, item in enumerate(channel_items)
        ]
        # 第 100 条：命令行 --addr 是"本次运行生效"的覆盖。旧实现只写 server_addr，
        # 而 server_addr 仅在频道列表为空时被读取 → 已有频道时该参数被静默忽略。
        # 这里把它作为**临时频道**插到首位并设为活动频道（不写回配置，见 _save_channels）。
        if addr_override:
            self.channels.insert(0, Channel("命令行地址", addr_override,
                                            owner=self, ephemeral=True))
        self.active_idx = 0

    # ---------- 生命周期 ----------

    def run(self, root=None, splash_win=None):
        """装配悬浮窗与面板、启动热键监听，并进入 Qt 主循环。

        v2.1：主循环由 Tk 的 `root.mainloop()` 改为 `QApplication.exec()`。

        两个参数都是"启动期遗留"：
        - `root`：Tk 时代的 splash 根窗。v2.1 的 `main()` 已不再创建它（改用
          `ui.splash`），保留形参只为兼容老调用方；传进来就尽力销毁。
        - `splash`：`ui.splash.SplashWindow`，界面就绪后关闭。

        必须保留的退出编排（顺序不能动）：
        - `running=False` 先置位，让工作线程的 `_post_ui` 立刻静默丢弃；
        - `_stop_hotkeys()` 打断热键线程的 GetMessageW；
        - `_flush_pending_save()` 兜底落盘第 64 条的未写出去抖；
        - 两阶段 stop（先全部 request_stop 再逐个 stop），避免 N 个共享频道
          串行 join 冻结退出。
        """
        global _TK_ROOT
        app_mod = _qt()
        self._qt_app = app_mod.ensure_app()
        # 兼容口：老调用方（或测试）仍可能传一个 Tk 根窗进来。Qt 的 QApplication 与
        # Tk 解释器争用同一个消息队列，而那个 Tk 顶层窗口在 Qt 事件循环里收不到
        # destroy，会变成只能杀进程才能关掉的幽灵窗（ui-038）。尽力收掉它。
        if root is not None:
            try:
                root.destroy()
                log.debug("已销毁启动期遗留的 Tk 窗口")
            except Exception:
                log.debug("销毁 Tk 窗口失败（Qt 界面照常启动）", exc_info=True)
        # 兜底 excepthook 在 main() 里按 `_TK_ROOT` 找父窗口；Qt 下没有 Tk 根，
        # 置 None 让它走"无父窗口"分支，而不是把一个已销毁的 Tk 对象递过去。
        _TK_ROOT = None
        self._build_ui()
        self._maybe_run_wizard()
        self._build_panel()
        self.start_hotkey()
        self._refresh_overlay()
        # 主循环：Poller 是 Qt 定时器，tick → poll（15ms 起、空闲退避到 50ms），
        # save_due → _flush_save（第 64 条的 500ms 去抖）。
        self._poller = app_mod.Poller()
        self._poller.tick.connect(lambda: _safe_call(self.poll))
        self._poller.save_due.connect(lambda: _safe_call(self._flush_save))
        self._poller.set_idle_interval(self._poll_idle_ms)
        self._poller.start()
        log.info("频道列表：")
        for i, ch in enumerate(self.channels):
            log.info("  [%d] %s -> %s", i, ch.name, ch.addr)
        log.info("控制台：Ctrl+Alt+←/→ 切换频道，Ctrl+Alt+↑/↓ 切换画面源，Ctrl+Alt+X 切换鼠标穿透")
        # 置位后接收线程才能安全投递 UI 回调（Qt 控件只能在主线程操作，
        # 早于 exec() 投递的队列项仍会被 poll 排空，但弹窗必须等到事件循环起来）
        self._mainloop_ready.set()
        # splash 收尾放在"窗口都已建好、即将进入主循环"这一刻：更早关会让用户看到
        # 一段时间没有任何窗口的空白期；更晚关则会压住悬浮窗。
        if splash_win is not None:
            try:
                splash_win.close()
                splash_win.deleteLater()
            except Exception:
                log.debug("关闭启动画面失败", exc_info=True)
        # B4（实现方案 §6）：启动后台查一次更新，命中时只改面板状态栏默认文本，失败静默
        # role="viewer"：判定的是"观看端这一端"有没有更新的安装包。
        update_check.start_background_check(
            self.cfg, lambda msg: self._post_ui(lambda m=msg: self._set_update_hint(m)),
            role="viewer")
        try:
            self._qt_app.exec()
        finally:
            self.running = False
            if self._poller is not None:
                self._poller.stop()
            self._stop_hotkeys()  # 第 C8 条：打断 GetMessageW，释放全局热键
            self._flush_pending_save()  # 第 64 条：兜底落盘去抖期间未写出的 viewer 配置
            # 第 60 条：两阶段停止——先并发给所有频道发停止信号（非阻塞），再逐个 join，
            # 避免 N 个共享频道各 join 2 秒串行冻结退出（详见 quit）。
            for ch in self.channels:
                ch.request_stop()
            for ch in self.channels:
                ch.stop()
            if self.windows is not None:
                try:
                    self.windows.close()
                except Exception:
                    log.debug("关闭窗口失败", exc_info=True)

    def quit(self):
        """退出：停止所有频道、退出主循环并关闭窗口。"""
        self.running = False
        if self._poller is not None:
            self._poller.stop()
        self._stop_hotkeys()  # 第 C8 条：打断 GetMessageW，释放全局热键
        self._flush_pending_save()  # 第 64 条：兜底落盘去抖期间未写出的 viewer 配置
        # 第 60 条：两阶段停止——先并发给所有频道发停止信号（非阻塞），再逐个 join。
        # 否则每个 ch.stop() 的 share.stop() 各 join 2 秒，N 个共享频道串行冻结主线程 2N 秒。
        for ch in self.channels:
            ch.request_stop()
        for ch in self.channels:
            ch.stop()
        # Qt 侧退出：关窗口 + 退出事件循环。`close()` 之后再 quit()，否则
        # 仍有可见窗口时事件循环会等到最后一个窗口关闭才真正返回。
        if self.windows is not None:
            try:
                self.windows.close()
            except Exception:
                log.debug("关闭窗口失败", exc_info=True)
        try:
            self._qt_app.quit()
        except Exception:
            pass

    # ---------- 频道管理（供面板调用） ----------

    def switch_channel(self, i):
        """切换到指定频道（下标越界时 clamp），并立即用该频道状态刷新悬浮窗。"""
        if not self.channels:
            return
        self.active_idx = max(0, min(i, len(self.channels) - 1))
        # item 42：活动频道变化后让面板选中跟随，否则源卡片/预览/共享按钮仍停在旧频道，
        # 而 Ctrl+Alt+↑/↓ 切的是 active_idx 的观看源 → 面板显示的频道与实际操作的频道不一致
        self._panel_selected = self.active_idx
        log.info("切换到频道[%s] %s",
                 self.channels[self.active_idx].name,
                 self.channels[self.active_idx].addr)
        self._refresh_overlay()
        if getattr(self, "panel", None) is not None:
            try:
                self._panel_refresh_sources()
                self._sync_share_button()
            except Exception:
                log.debug("切换频道后面板刷新失败", exc_info=True)

    def add_channel(self, name, addr):
        """新增频道：校验地址合法且不重复（按规范形去重），写回配置，返回新频道下标。"""
        addr = (addr or "").strip()
        if not addr:
            raise ValueError("频道地址不能为空")
        # 第 94 条：先校验+规范化新地址（端口非法即抛 ValueError，由调用方显示原因，
        # 避免垃圾地址落盘后接收线程无限重试只显"断开"）；再按规范形去重，杜绝
        # localhost:5700 与 127.0.0.1:5700 并存触发同用户重复登录死循环。
        new_canon = _canonical_addr(addr)
        with self._channels_lock:
            for ch in self.channels:
                try:
                    ch_canon = _canonical_addr(ch.addr)
                except ValueError:
                    continue   # 既有频道地址非法（历史遗留落盘）：不参与去重，也不阻断新增
                if ch_canon == new_canon:
                    raise ValueError("频道地址已存在: %s" % addr)
            name = (name or "").strip() or ("频道%d" % (len(self.channels) + 1))
            self.channels.append(Channel(name, addr, owner=self))
            self._save_channels()
            idx = len(self.channels) - 1
        log.info("新增频道[%s] %s", name, addr)
        return idx

    def remove_channel(self, i):
        """移除频道：若删除的是活动频道则切到相邻频道；写回配置。"""
        if not self.channels:
            return
        i = max(0, min(i, len(self.channels) - 1))
        with self._channels_lock:
            was_active = (i == self.active_idx)
            removed = self.channels.pop(i)
            if was_active:
                self.active_idx = max(0, min(i, len(self.channels) - 1))
            elif self.active_idx > i:
                self.active_idx -= 1
        # 第 106 条（B7）：stop()（含共享会话 join，最多 2 秒）与落盘都移到
        # _channels_lock 之外——接收线程的 _save_channels 也在抢这把锁，被挡住就
        # 是 2 秒不读帧；主线程这边则是"删除频道"卡住界面。
        removed.stop()
        log.info("删除频道[%s] %s", removed.name, removed.addr)
        self._save_channels()
        self._refresh_overlay()

    def get_channels_snapshot(self):
        """返回 [{"name","addr","status","fps","latency","video","codec"}]，实时读取。"""
        snapshot = []
        for ch in self.channels:
            with ch.lock:
                fps = ch.fps
                latency = ch.effective_latency_ms()
            snapshot.append({
                "name": ch.name,
                "addr": ch.addr,
                "status": ch.status,
                "auth_msg": ch.auth_msg,  # 第 104 条（B10）：认证失败具体原因，面板据此显示
                "fps": fps,
                "latency": latency,  # 端到端延迟（RTT/2，0 表示暂无数据）
                "latency_p95": ch.latency_percentiles()[1],  # E4：30s 窗口 P95（ms，0=暂无）
                "video": ch.video_mode,  # 是否视频编码流（展示用）
                "codec": ch.cur_codec,   # 当前视频流编码类型（H.264/HEVC，展示用）
            })
        return snapshot

    def _save_channels(self):
        """将当前频道列表（name/addr/auth）写回配置（线程安全）。

        第 100 条：跳过命令行 `--addr` 临时加入的频道（ch.ephemeral），
        避免每次带参数启动都往 config.json 里追加一条永久频道。
        """
        with self._channels_lock:
            self.cfg["viewer"]["channels"] = [
                {
                    "name": ch.name,
                    "addr": ch.addr,
                    **({"auth": ch.auth} if ch.auth else {}),
                }
                for ch in self.channels
                if not getattr(ch, "ephemeral", False)
            ]
            self._save_cfg()

    def _schedule_save(self):
        """合并短时间内的多次 viewer 配置写入（第 64 条）。

        滑块拖动（旧版 ttk.Scale、现为 QSlider 的 `valueChanged`）在拖动过程中连续
        触发，若每次都 save_config 整份 JSON（写 tmp + os.replace）会造成几十到上百次
        全盘写、拖动卡顿。这里改为去抖：每次改动重置一个 0.5s 定时器，只在停手后
        落盘一次。退出时由 `_flush_pending_save` 兜底，避免最后一次改动丢失。

        v2.1：定时器由 `root.after` 换成 `Poller`（QTimer，单次 500ms）。
        `_save_after_id` 保留为"有未写出的改动"标记——它的语义从"Tk after 句柄"
        变成"布尔哨兵"，因为 QTimer 的重启由 Poller 自己处理，外部不需要取消句柄。
        """
        self._save_after_id = True
        poller = getattr(self, "_poller", None)
        if poller is None:
            # 主循环尚未装配（_build_panel 期间或测试直接调）：退化成立即落盘，
            # 不丢改动。宁可多写一次，也不要让滑块改完的配置随进程消失。
            self._flush_save()
            return
        try:
            poller.schedule_save()
        except Exception:
            log.debug("去抖定时器启动失败，改为立即落盘", exc_info=True)
            self._flush_save()

    def _flush_save(self):
        """立即落盘待写的 viewer 配置（去抖到期或退出兜底时调用）。"""
        if self._save_after_id is None:
            return          # 没有待写改动：避免每次 tick/退出都白写一份 JSON
        self._save_after_id = None
        try:
            self._save_cfg()
        except Exception:
            log.debug("保存 viewer 配置失败", exc_info=True)

    def _flush_pending_save(self):
        """退出兜底：取消未到期的去抖定时器并立即落盘，避免最后一次改动丢失。"""
        poller = getattr(self, "_poller", None)
        if poller is not None:
            try:
                poller.cancel_save()
            except Exception:
                log.debug("取消去抖定时器失败", exc_info=True)
        self._flush_save()

    def _post_ui(self, fn):
        """把回调交给主线程执行（子线程调用，退出中静默丢弃）。

        第 92 条：除 root 为空外，还拦截「mainloop 未就绪」与「已进入退出」两种状态。
        第 108 条（B14）：改为**只入队**，不再从工作线程直接 `root.after`。原来的
        `running` 判断与 `root.after` 之间是 TOCTOU 窗口——quit() 正在销毁 Tcl 解释器时
        仍可能向其投递命令，那是解释器层崩溃/挂起，末尾的 except 兜不住。回调统一由
        `poll` 在 Tk 主线程里 `_drain_ui_queue` 执行。
        """
        if not self.running:
            return
        ready = getattr(self, "_mainloop_ready", None)
        if ready is not None and not ready.is_set():
            return
        try:
            self._ui_queue.put(fn)
        except Exception:
            pass

    def _drain_ui_queue(self):
        """主线程：执行工作线程投递的 UI 回调（第 108 条 / B14）。

        单次最多执行 64 个，避免某次 poll 被大量回调拖住；剩余的下一个 15ms 周期继续。
        """
        for _ in range(64):
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                return
            try:
                fn()
            except Exception:
                log.warning("UI 回调执行失败", exc_info=True)

    def _on_peers_changed(self):
        """频道 peers 更新回调（主线程）：立即刷新画面源卡片、房间区与共享按钮。"""
        if self.running and self.panel is not None:
            try:
                self._panel_refresh_sources()
            except Exception:
                pass
            try:
                self._panel_refresh_room()
            except Exception:
                pass

    def _panel_target_idx(self):
        """面板操作目标频道：列表选中行优先，无选中时跟随活动频道。"""
        if self._panel_selected is not None and self.channels:
            return min(self._panel_selected, len(self.channels) - 1)
        return self.active_idx if self.channels else None

    # ---------- 设置方法（供面板调用） ----------

    # ---------- 设置方法（供面板调用） ----------

    def set_display_width(self, v):
        self.display_width = max(WIDTH_MIN, min(WIDTH_MAX, int(v)))
        # 悬浮窗的显示宽度是它自己的状态（旧版靠 label 尺寸隐式生效）；
        # Qt 下 QLabel 不会自动把窗口撑开，必须显式告知。
        if self.windows is not None:
            try:
                self.windows.overlay.set_display_width(self.display_width)
            except Exception:
                log.debug("设置悬浮窗宽度失败", exc_info=True)
        self.cfg["viewer"]["display_width"] = self.display_width
        self._schedule_save()  # 第 64 条：拖动滑块时去抖落盘，画面重绘仍即时
        self._refresh_overlay()

    def set_alpha(self, v):
        self.alpha = max(ALPHA_MIN, min(ALPHA_MAX, float(v)))
        if self.windows is not None:
            try:
                # 旧版 `root.attributes("-alpha", ...)`；Qt 用 setWindowOpacity，
                # 见 OverlayWindow.set_alpha。它对整窗（含子控件）生效。
                self.windows.overlay.set_alpha(self.alpha)
            except Exception:
                log.debug("设置悬浮窗透明度失败", exc_info=True)
        self.cfg["viewer"]["alpha"] = self.alpha
        self._schedule_save()  # 第 64 条：拖动滑块时去抖落盘，透明度调整仍即时

    def apply_layout_preset(self, key, screen_w=None):
        """一键切换悬浮窗布局预设（大宽屏 / 标准 / 小地图）；未知档位返回 False。

        宽度在屏幕余量内夹紧：用户在 1366 窄屏上点「大宽屏」不该得到一个伸到屏幕外、
        右侧被裁掉的悬浮窗。两步都走既有 set_* 通道（去抖落盘 + 即时重绘），
        滑块与数字标签由面板回调 _on_layout_preset 同步。
        """
        preset = LAYOUT_PRESETS.get(key)
        if preset is None:
            return False
        _, width, alpha = preset
        self.set_display_width(fit_display_width(screen_w, width))
        self.set_alpha(alpha)
        return True

    def set_click_through(self, b):
        """设置鼠标穿透。

        v2.1：Qt 侧必须用 `WindowTransparentForInput` 才能真正让窗口"不接收点击"
        ——只写 win32 的 `WS_EX_TRANSPARENT`（`apply_click_through` 做的事）在
        Qt 窗口上不会改变事件分发，鼠标仍会被窗口吃掉。因此这里先走 Qt 的原生
        机制，再调用既有的 win32 样式同步（保留 `WS_EX_NOACTIVATE`/`TOOLWINDOW`
        这些反作弊与任务栏行为）。
        """
        self.click_through = bool(b)
        if self.windows is not None:
            try:
                self.windows.overlay.set_click_through(self.click_through)
            except Exception:
                log.debug("设置 Qt 鼠标穿透失败", exc_info=True)
        self.apply_click_through()
        self.cfg["viewer"]["click_through"] = self.click_through
        self._schedule_save()  # 第 64 条：去抖落盘，穿透切换的 win32 效果仍即时

    def set_panel_topmost(self, b):
        self.panel_topmost = bool(b)
        if self.windows is not None:
            try:
                # `PanelWindow.set_topmost` 内部处理了"改窗口标志会重建原生窗口、
                # 已显示时必须重新 show"这个 Qt 特有陷阱，调用方不要自己动 flags。
                self.windows.panel.set_topmost(self.panel_topmost)
            except Exception:
                log.debug("设置面板置顶失败", exc_info=True)
        self.cfg["viewer"]["panel_topmost"] = self.panel_topmost
        self._schedule_save()  # 第 64 条：去抖落盘，置顶切换仍即时

    # ---------- 悬浮窗（Qt） ----------

    def _build_ui(self):
        """创建悬浮窗并接好右键菜单 / Esc 退出。

        v2.1：整段 tkinter 建窗（overrideredirect / -topmost / -alpha / Label.pack /
        bind）换成 `ui.viewer.app.ViewerWindows`。几个必须知道的替换：
        - `root.attributes("-alpha")` → `OverlayWindow.set_alpha`（setWindowOpacity）
        - `overrideredirect(True)` → `FramelessWindowHint`（在 OverlayWindow 内部）
        - `<Button-1>/<B1-Motion>` 拖动 → OverlayWindow 自己的 mouse 事件，
          因此 `_on_drag_start/_on_drag_move` 在此不再 bind，只在别处保留兼容入口
        - `<Button-3>` 右键菜单 → `CustomContextMenu` + `customContextMenuRequested`
        """
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QKeySequence, QShortcut
        from PySide6.QtWidgets import QMenu

        app_mod = _qt()
        self.windows = app_mod.ViewerWindows(
            title="%s · 连接中…" % APP_TITLE,
            display_width=self.display_width,
            alpha=self.alpha,
            click_through=self.click_through,
            panel_topmost=self.panel_topmost,
            background_image=self.cfg["viewer"].get("background_image") or "",
        )
        overlay = self.windows.overlay
        # 旧名保留：`Channel`/测试按 `owner.label`、`owner.status_overlay` 取用。
        self.label = overlay.label
        self.status_overlay = overlay.status_overlay

        # 右键菜单：旧版是 tk.Menu + tk_popup，这里用 QMenu。
        # `_on_right_click` 保留为唯一弹出入口（签名兼容两种 event）。
        self.menu = QMenu()
        self.menu.addAction("切换鼠标穿透 (Ctrl+Alt+X)", self.toggle_click_through)
        self.menu.addAction("显示控制台", self._panel_show)
        self.menu.addAction("退出", self.quit)
        overlay.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        overlay.customContextMenuRequested.connect(lambda _pos: self._on_right_click())

        # Esc 退出：旧版 root.bind("<Escape>")；Qt 用窗口级 QShortcut。
        # 存引用，否则 QShortcut 被回收后快捷键失效。
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), overlay)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(lambda: _safe_call(self.quit))

        overlay.show()
        self._position_top_right()

        self.hwnd = self._get_hwnd()
        self.apply_click_through()
        if self.click_through:
            log.info("鼠标穿透已开启，按 Ctrl+Alt+X 关闭穿透后可使用右键菜单/拖动/Esc 退出")
        else:
            log.info("鼠标穿透已关闭，可拖动窗口，右键菜单/Esc 退出，按 Ctrl+Alt+X 开启穿透")

    def _build_panel(self):
        """装配"联机一眼画面控制台"控制面板（Qt）并接好全部回调。

        v2.1：整段 ttk 建窗（Toplevel / Treeview x3 / Scale / Checkbutton / Entry）
        换成 `ui.viewer.panel.PanelWindow`。职责划分：
        - **面板负责**控件与它们的即时外观（行高亮、状态点、滑块回显）；
        - **本类负责**业务（切换频道、开关共享、落盘），通过 Qt 信号接入。

        必须保留的既有语义：
        - 关闭面板 = 隐藏而非退出（`_panel_hide`）；
        - 首次与刷新后各让位一次（旧版注释：面板宽度以刷新后为准）；
        - 500ms / 200ms 两条刷新链由 `_panel_refresh_list/_preview` 自己续排。
        """
        panel = self.windows.panel
        self.panel = panel

        # ---------- 信号接线 ----------
        # 全部经 `_safe_call` 包一层：Qt 直连槽里抛出的异常会沿 emit() 冒回事件分发点，
        # 一次业务异常就能让后续点击全部失效（Tk 的 command 回调不易这样连锁），
        # 因此每个入口都兜住。
        w = self.windows
        w.channel_activated.connect(lambda i: _safe_call(lambda: self._panel_switch(i)))
        w.channel_add_requested.connect(lambda: _safe_call(self._panel_add))
        w.channel_remove_requested.connect(lambda i: _safe_call(lambda: self._panel_remove_idx(i)))
        w.share_toggled.connect(lambda: _safe_call(self._panel_toggle_share))
        w.source_activated.connect(lambda sid: _safe_call(lambda: self._panel_switch_source(sid)))
        w.member_share_requested.connect(
            lambda mid: _safe_call(lambda: self._panel_request_share_mid(mid)))
        w.layout_preset_clicked.connect(lambda k: _safe_call(lambda: self._on_layout_preset(k)))
        w.width_changed.connect(lambda v: _safe_call(lambda: self._on_display_width(v)))
        w.alpha_changed.connect(lambda a: _safe_call(lambda: self._on_alpha(a * 100.0)))
        w.click_through_toggled.connect(lambda b: _safe_call(lambda: self.set_click_through(b)))
        w.topmost_toggled.connect(lambda b: _safe_call(lambda: self.set_panel_topmost(b)))
        w.background_pick_requested.connect(lambda: _safe_call(self._panel_pick_background))
        w.diagnostics_requested.connect(lambda: _safe_call(self._run_diagnostics))
        w.about_requested.connect(lambda: _safe_call(self._show_about))
        w.quit_requested.connect(lambda: _safe_call(self.quit))

        # ---------- 面板状态变量 ----------
        self._panel_selected = None          # 预览/操作目标行；None 时跟随活动频道
        self._panel_known_count = None       # 上次列表行数（行数变化时重置选中）
        self._panel_suppress_select = False  # 重建列表时抑制选择事件
        self._status_after_id = None         # 底部状态标签的恢复定时器
        self._panel_last_serial = -1         # 预览已绘制的帧序号，避免重复缩放
        self._panel_last_idx = -1            # 预览已绘制的频道下标
        self._preview_info_cache = None      # 预览小字缓存 (text, info)，未变则跳过
        self._panel_photo = None             # 预览 QPixmap 引用（防被回收/便于比对）
        self._panel_user_moved = False
        self._status_timer = None            # 状态栏恢复定时器
        self._room_selected_mid = None       # 房间区选中成员 id

        # 滑块初值与配置对齐（幂等：ViewerWindows 建窗时已设过一次，
        # 这里再同步一次，以便把配置手改过的值拉回一致）
        try:
            panel.set_width_value(self.display_width)
            panel.set_alpha_value(self.alpha)
        except Exception:
            log.debug("同步面板滑块初值失败", exc_info=True)

        panel.show()
        # 定位到悬浮窗左侧（悬浮窗已由 _build_ui 定位，见 _position_panel_left_of）
        self._position_panel_left_of()

        # 立即刷新一次，并进入 500ms / 200ms 周期调度
        self._panel_refresh_list()
        self._panel_refresh_preview()
        # 首次刷新会填充列表/预览内容，面板尺寸以刷新后为准——按最终尺寸再让位一次。
        self._position_panel_left_of()

    def _panel_pick_background(self):
        """选择面板背景图（D1）：写入配置并立即应用。

        旧版没有这个入口（配色写死在 ui_common 里），`background_image` 是
        `ui` 包新增的能力；这里只负责"选文件 + 落配置"，铺图由面板自己处理。
        """
        from PySide6.QtWidgets import QFileDialog

        try:
            path, _ = QFileDialog.getOpenFileName(
                self.panel, "选择背景图", "",
                "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        except Exception:
            log.debug("打开背景图选择框失败", exc_info=True)
            return
        if not path:
            return
        ok = False
        try:
            ok = bool(self.windows.panel.apply_background_image(path))
        except Exception:
            log.info("面板背景图应用失败，保持纯色", exc_info=True)
        if ok:
            self.cfg["viewer"]["background_image"] = path
            self._schedule_save()
            self._panel_set_status("已应用背景图")
        else:
            self._panel_set_status("背景图加载失败，保持纯色", error=True)

    # ---------- 面板：显示/隐藏 ----------

    def _panel_hide(self):
        """关闭面板：隐藏而非退出程序。"""
        if self.panel is not None:
            self.panel.hide()

    def _panel_show(self):
        """重新显示面板（悬浮窗右键菜单"显示控制台"），并复位自动跟随。

        G3/ui-034（2026-09-24）：`_panel_user_moved` 旧实现一旦置位就永不复位（只有
        重启 viewer 才能恢复跟随），而 docstring 声称"重新显示时就在正确位置"。
        重新显示是用户可见的复位入口：清掉手动标记后按当前小窗重新让位。

        v2.1：`deiconify()+lift()+attributes("-topmost")` → `show()+raise_()`；
        置顶由 `PanelWindow.set_topmost` 统一处理（改窗口标志会重建原生窗口，
        已显示时必须重新 show，这个坑封装在面板里）。
        """
        if self.panel is None:
            return
        self._panel_user_moved = False
        # 面板此刻可能停在用户位置：旧坐标不能用来重判"用户挪动"，几何也必须重算。
        # 注意不要清 `_float_left`——它是"悬浮窗左缘已知值"，下面紧接着的让位要靠它；
        # 清掉会让 `_position_panel_left_of` 在 `float_left is None` 处直接 return，
        # 与"重新显示即复位让位"（G3/ui-034）自相矛盾。
        self._panel_auto_xy = None
        self.panel.show()
        self.panel.raise_()
        if self.panel_topmost:
            self.panel.set_topmost(True)
        self._position_panel_left_of()

    def _panel_visible(self):
        """面板是否真实可见（隐藏后 isVisible() 为假）。

        隐藏时周期刷新应跳过加锁拷贝/缩放/QPixmap 转换/重建列表等重活，
        避免不可见地白烧 CPU；但仍需续排定时器，待重新显示后自动恢复。
        查询失败时按"可见"处理，宁可多刷一次也不要让刷新链断掉。
        """
        if self.panel is None:
            return False
        try:
            return bool(self.panel.isVisible())
        except Exception:
            return True

    # ---------- 面板：列表/预览刷新（均由 QTimer 续排） ----------

    def _panel_refresh_list(self):
        """每 500ms 刷新频道列表：状态点、帧率、活动行高亮，保留选中行。

        第 115 条（C4）：行数不变时只更新值发生变化的行，不再全删全建
        ——旧版每 500ms delete+insert 全部行，滚动位置与焦点都被拽动。
        `PanelWindow.set_channels` 内部已按该口径实现（`_sync_count` 增量），
        因此本方法只负责"取快照 + 推给面板"。

        第 91 条：任何异常都必须被吞掉并让定时器续排，否则一次列表刷新失败
        会让 fps/状态永久停更，而悬浮窗仍在动 → 程序看着"半活"。
        """
        if not self.running or self.panel is None:
            return
        if not self._panel_visible():
            # 面板隐藏：跳过重建（不可见时白烧 CPU），但续排定时器待显示后恢复
            self._schedule_panel_refresh(self._panel_refresh_list, 500)
            return
        try:
            snapshot = self.get_channels_snapshot()
            n = len(snapshot)
            if n != self._panel_known_count:
                # 行数变化：选中重置为活动频道
                self._panel_selected = self.active_idx if n else None
                self._panel_known_count = n
            self._panel_suppress_select = True
            self.panel.set_channels(snapshot, self.active_idx)
            if self._panel_selected is not None and n and 0 <= self._panel_selected < n:
                # 面板内部保留选中态；这里只把 selected_channel 拉回业务口径
                try:
                    self.panel._selected_channel = int(self._panel_selected)
                except Exception:
                    pass
            self._panel_suppress_select = False
            self._sync_share_button()
            self._panel_refresh_sources()
            self._panel_refresh_room()
        except Exception:
            # 第 91 条：原先各步骤全裸奔，任一抛异常会在续排之前逃出 →
            # 列表刷新永久停更（fps/状态陈旧、源列表不再更新）。
            log.warning("频道列表刷新失败，跳过本次（定时器续排，不停更）", exc_info=True)
        finally:
            # 异常路径下也复位选中抑制标志，避免中途抛出后卡在 True
            # 致用户点击行永久失效。
            self._panel_suppress_select = False
            self._schedule_panel_refresh(self._panel_refresh_list, 500)

    def _schedule_panel_refresh(self, fn, ms):
        """续排一次面板刷新（第 91 条：异常路径也必须走到这里）。

        v2.1：`panel.after(ms, fn)` → `QTimer.singleShot`。用面板自身作为
        定时器父子对象，面板销毁时定时器随之取消，避免退出时回调打到死控件上。
        """
        panel = self.panel
        if panel is None:
            return
        try:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(int(ms), panel, lambda: _safe_call(fn))
        except Exception:
            log.debug("面板刷新定时器续排失败", exc_info=True)

    def _panel_refresh_preview(self):
        """每 200ms 刷新预览区：显示选中（默认活动）频道的最近一帧缩放图。"""
        if not self.running or self.panel is None:
            return
        if not self._panel_visible():
            # 面板隐藏：跳过取锁/缩放/QPixmap，但续排定时器待显示后恢复
            self._schedule_panel_refresh(self._panel_refresh_preview, 200)
            return
        try:
            idx = self._panel_selected if self._panel_selected is not None else self.active_idx
            frame = None
            name = None
            status = None
            auth_msg = ""
            serial = 0
            changed = True
            if self.channels and 0 <= idx < len(self.channels):
                ch = self.channels[idx]
                name, status = ch.name, ch.status
                auth_msg = ch.auth_msg
                with ch.lock:
                    serial = ch.frame_serial
                changed = (idx != self._panel_last_idx or serial != self._panel_last_serial)
                if changed:
                    with ch.lock:
                        if ch.last_frame is not None:
                            frame = ch.last_frame   # 第 105 条（B5）：只取引用
            if frame is not None:
                if changed:
                    fh, fw = frame.shape[:2]
                    if fw > 0 and fh > 0:
                        pix = self._preview_pixmap(frame, fw, fh)
                        if pix is not None:
                            info = self._preview_info_text(name, status, auth_msg)
                            self.panel.set_preview_pixmap(pix, info)
                            # 先让面板指向新图再释放旧引用：与旧版 ImageTk 同款顺序，
                            # 避免"label 仍显示旧图时旧图被删"的瞬时错帧。
                            self._panel_photo = pix
                            self._preview_info_cache = info
                            self._panel_last_serial = serial
                            self._panel_last_idx = idx
            else:
                # 仅当目标频道确无可用画面（未在线/首帧未到）才清空预览；
                # 流静止（serial 未变）但频道仍在线时保留上一帧，避免画面反复闪空
                clear = True
                if self.channels and 0 <= idx < len(self.channels):
                    with self.channels[idx].lock:
                        clear = (self.channels[idx].status != "receiving"
                                 or self.channels[idx].last_frame is None)
                if clear:
                    self._panel_last_serial = -1
                    self._panel_last_idx = -1
                    info = self._preview_info_text(name, status, auth_msg)
                    # 旧版第 102 条的 Tk 陷阱（image=None 被丢弃导致永久刷屏）在 Qt 下
                    # 不存在：PreviewSurface.clear_pixmap 直接把 _pixmap 置 None 并重绘。
                    self.panel.set_preview_text("暂无画面", info)
                    self._panel_photo = None
                    self._preview_info_cache = info
        except Exception:
            # 第 91 条：一帧异常形状（解码出灰度 (H,W)、通道数不符）曾让预览永久停更，
            # 而悬浮窗仍动 →「半活」。兜底后记录、跳过本次，finally 续排定时器。
            # 第 102 条：同一条错误每 200ms 刷一条会淹没真问题，改为 60 秒最多记一次。
            now_err = time.monotonic()
            if now_err - getattr(self, "_preview_err_at", 0.0) >= 60.0:
                self._preview_err_at = now_err
                log.warning("面板预览刷新失败，跳过本次（定时器续排，不停更）", exc_info=True)
        finally:
            self._schedule_panel_refresh(self._panel_refresh_preview, 200)

    @staticmethod
    def _preview_pixmap(frame, fw, fh):
        """把一帧 BGR 缩成预览用 QPixmap（宽 320，高上限 165）；失败返回 None。

        上限 165 是旧版就有的约束：预览过高会把面板撑开。缩放必须在缩略尺寸上做
        （先缩放再转图），全分辨率转 QPixmap 再缩放会白拷一份 1080p 像素。
        """
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtGui import QImage, QPixmap

            new_w, new_h = 320, max(1, int(round(fh * 320.0 / fw)))
            if new_h > 165:
                new_w, new_h = max(1, int(round(fw * 165.0 / fh))), 165
            # 与 `ui/viewer/overlay.py::show_frame` 同一套写法，理由见那里的长注释：
            # PySide6 的 `QImage(ptr, w, h, bpl, fmt)` 不持有 Python 侧所有权，对
            # 非 4 字节对齐的行宽（如 854*3=2562）会读越界，实测直接崩进程；
            # 必须让 QImage 自己分配内存再用 bits() 写像素。
            if not frame.flags.c_contiguous:
                frame = np.ascontiguousarray(frame)
            img = QImage(fw, fh, QImage.Format.Format_BGR888)
            if img.isNull():
                return None
            bpl = img.bytesPerLine()
            row_bytes = fw * 3
            plane = np.ascontiguousarray(frame).reshape(fh, row_bytes)
            dst = np.frombuffer(img.bits(), dtype=np.uint8)
            if bpl == row_bytes:
                dst[:row_bytes * fh] = plane.reshape(-1)
            else:
                dst.reshape(fh, bpl)[:, :row_bytes] = plane
            del dst, plane
            # 赋值给新名字：`img` 要活到 fromImage 之后
            scaled = img.scaled(
                new_w, new_h,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            # QPixmap.fromImage 做深拷贝，与上面的 QImage 缓冲解绑
            return QPixmap.fromImage(scaled)
        except Exception:
            log.debug("预览缩放失败", exc_info=True)
            return None

    def _preview_info_text(self, name, status, auth_msg):
        """预览小字："频道名 · 状态"（认证态优先显示具体原因）。"""
        if name is None:
            return ""
        label = auth_msg if status == "auth" and auth_msg else STATUS_TEXT.get(status, status)
        return "%s · %s" % (name, label)

    # ---------- 面板：列表交互 ----------

    def _panel_on_select(self, idx):
        """单击行：仅将该行设为预览目标，不切换活动频道。

        v2.1：旧版从 `tree.selection()` 反查下标；Qt 面板在行被激活时直接把下标
        交给 `channel_activated`，因此这里收下标参数。`idx=None` 仍按"无目标"处理。
        """
        if self._panel_suppress_select or idx is None:
            return
        self._panel_selected = int(idx)
        # 选中目标频道变化后同步源列表高亮
        try:
            self._panel_refresh_sources()
        except Exception:
            log.debug("选中频道后刷新源列表失败", exc_info=True)

    def _panel_on_double(self, idx):
        """双击行：切换到该频道（Qt 面板把"双击/圆标点击"统一成 channel_activated）。"""
        if idx is None:
            return
        self._panel_switch(int(idx))

    def _panel_switch(self, idx=None):
        """切换活动频道到选中行（列表双击或左侧圆标）。"""
        if idx is None:
            if self._panel_selected is None:
                self._panel_set_status("请先在列表中选择频道", error=True)
                return
            idx = self._panel_selected
        if not self.channels or not (0 <= idx < len(self.channels)):
            self._panel_set_status("频道不存在", error=True)
            return
        self.switch_channel(idx)
        self._panel_selected = idx
        self._panel_set_status("已切换到：%s" % self.channels[idx].name)

    def _panel_add(self):
        """从输入框读取"名称/地址"并添加频道；失败时在底部状态标签显示红色错误。

        v2.1 现状（如实说明，不隐瞒）：旧版面板有常驻的"名称/地址"两个 Entry，
        本方法直接读 `_name_var` / `_addr_var`。新面板（`ui/viewer/panel.py`）
        只有侧栏的"+"按钮，**没有常驻输入行，`ui/dialogs.py` 也没有提供频道输入
        对话框**（只有 About/Credentials/Wizard/Diagnostics/Notice 五个）。

        因此本轮**不新建控件**（`ui/` 包不在本任务改动范围内），改为从配置里的
        默认地址新建一个频道——即"点 + 立即得到一条可编辑的频道"，用户随后在
        配置里改地址。这是能力缺口，不是等价迁移，已在交付说明里列为遗留项。
        """
        addr = self.cfg["viewer"].get("server_addr") or ""
        try:
            idx = self.add_channel("", addr)
        except ValueError as exc:
            self._panel_set_status("%s（请在 config.json 的 viewer.channels 中添加）" % exc,
                                   error=True)
            return
        self._panel_selected = idx
        self._panel_known_count = len(self.channels)  # 同步行数，保留新行选中
        self._panel_set_status("已添加频道：%s" % self.channels[idx].name)

    def _panel_remove(self):
        """删除选中的频道。"""
        idx = self._panel_selected
        if idx is None or not self.channels or not (0 <= idx < len(self.channels)):
            self._panel_set_status("请先在列表中选择要删除的频道", error=True)
            return
        name = self.channels[idx].name
        self.remove_channel(idx)
        self._panel_selected = self.active_idx
        self._panel_known_count = len(self.channels)
        self._panel_set_status("已删除频道：%s" % name)

    def _panel_remove_idx(self, idx):
        """删除指定下标的频道（面板把行下标直接交过来时用）。

        与 `_panel_remove` 的差别只在"要删哪一行"：`_panel_remove` 用当前选中行，
        这里用信号带来的下标。真正的删除逻辑复用同一份，不重复实现。
        """
        self._panel_selected = int(idx)
        self._panel_remove()

    # ---------- 面板：画面源列表与共享开关 ----------

    def _target_channel(self):
        """返回操作目标频道（选中优先，无选中跟随活动频道）。"""
        idx = self._panel_target_idx()
        if idx is None or not self.channels or not (0 <= idx < len(self.channels)):
            return None
        return self.channels[idx]

    def _sync_share_button(self):
        """按目标频道的 share_enabled 刷新共享按钮文本（样式由面板统一管）。"""
        if self.panel is None or not self.channels:
            return
        ch = self._target_channel()
        on = bool(ch is not None and ch.share_enabled)
        try:
            self.panel.set_share_state(on)
        except Exception:
            log.debug("刷新共享按钮状态失败", exc_info=True)

    def _panel_refresh_sources(self):
        """刷新"画面源"列表：目标频道的 local + peers，正在观看的一行高亮。

        第 115 条（C4）：行数与序列均未变时跳过改控件——由
        `PanelWindow.set_sources` 内部按行增量更新实现（`_attach_rows` 只在新建
        行时挂载，行内容走 `update_data`），因此不会每 500ms 重建控件。
        """
        if self.panel is None:
            return
        ch = self._target_channel()
        sources = []
        current = "local"
        if ch is not None:
            with ch.lock:
                peers = list(ch.peers)
                watching = ch.watch_source
            current = watching
            active = (0 <= self.active_idx < len(self.channels)
                      and self.channels[self.active_idx] is ch)
            # local 行
            sources.append(("local", "本地画面（%s）" % ch.name, "本机共享",
                            bool(active and watching == "local")))
            # 队友行
            for p in peers:
                sid = p.get("id")
                # B8：共享者侧会话已停但仍未注销的"幽灵源"标出无信号，避免观众选中后
                # 停在最后一帧却毫无提示
                pname = "队友 · %s" % (p.get("name") or sid)
                if p.get("stale"):
                    pname += "（无信号）"
                sources.append((sid, pname, p.get("addr") or "",
                                bool(active and watching == sid)))
        try:
            self.panel.set_sources(sources, current)
        except Exception:
            log.warning("画面源列表刷新失败", exc_info=True)

    def _room_rows_of(self, ch):
        """把房间成员列表转成面板行 (mark, member, state, mid)。

        与画面源区**分工**（不重复）：
        - 画面源区列的是"可订阅的源"（正在共享的人）；
        - 房间区列的是"房间里所有人"（含没在共享的人）——这是画面源区**没有**的
          信息，也是"我这边看不到你，你开一下共享"这句话能成立的前提。
        """
        if ch is None:
            return []
        with ch.lock:
            members = ch.room_members
            watching = ch.watch_source
        if members is None:
            # 服务端没提供房间信息（旧版共享端）——**如实说**，不谎称"只有我"。
            return []
        rows = []
        for m in members:
            mid = m.get("id")
            name = m.get("name") or mid
            if m.get("self"):
                name = "%s（我）" % name
            # 状态列：优先说"正在共享"（那是可被订阅的），再说"在看谁"。
            if m.get("sharing"):
                state = "正在共享"
                if m.get("stale"):
                    state += "（无信号）"
            elif m.get("watching") and m["watching"] != "local":
                state = "在看队友"
            else:
                state = "未共享"
            # "▶ 观看中"标的是**本机正在看的那一路**（`ch.watch_source`），
            # 不是"这个成员在看谁"（`m["watching"]`，那是 host 记的**对方**的订阅）。
            # 两者混用会标错行：把"张三在看李四"当成"我在看张三"。
            # 自己那一行永不标——自己看自己不是"正在观看某个源"。
            mark = "▶ 观看中" if (watching == mid and not m.get("self")) else ""
            rows.append((mark, name, state, mid))
        return rows

    def _panel_refresh_room(self):
        """刷新"小队房间"列表：全员名单 + 状态。

        旧版手工维护 Treeview 的"结构未变则只改值"，现在由
        `PanelWindow.set_room` 内部按行增量更新；这里只负责取数。
        房间名并入分组标题（空名时退回产品名），由面板处理。
        """
        if self.panel is None:
            return
        ch = self._target_channel()
        rows = self._room_rows_of(ch)
        room_name = ""
        if ch is not None:
            with ch.lock:
                room_name = ch.room_name or ""
        try:
            self.panel.set_room(rows, room_name)
        except Exception:
            log.warning("房间列表刷新失败", exc_info=True)

    @staticmethod
    def _room_tags(mark, state):
        """房间行的状态归类："正在共享"=online、"无信号"=error、其余=offline。

        旧版返回 ttk Treeview 的 tag 名；Qt 面板用 `StatusDot` 的状态名表达同一件事，
        因此这里返回状态字符串——语义不变（无信号优先于正在共享），载体换了。
        """
        if "无信号" in state:
            return "error"
        if "正在共享" in state:
            return "online"
        return "offline"

    def _room_member_at(self, event=None):
        """取当前选中位置对应的房间成员；返回 (mid, member_dict) 或 (None, None)。

        旧版支持"给 event 就按鼠标所在行取"，Qt 面板把这件事交给行控件自身的
        点击信号（`member_share_requested` 直接带 mid），因此这里只保留"按已选成员
        取"的路径——「请求共享」按钮走的就是它，选中态由 `_room_selected_mid` 记着。
        `event` 参数保留以兼容既有调用签名。
        """
        return self._room_member_at_for(getattr(self, "_room_selected_mid", None))

    def _room_member_at_for(self, mid):
        """按成员 id 直接取 member dict（面板信号带 id 时用，无需依赖选中态）。"""
        ch = self._target_channel()
        if ch is None or not mid:
            return None, None
        with ch.lock:
            members = ch.room_members or []
            for m in members:
                if m.get("id") == mid:
                    return mid, dict(m)
        return mid, None

    def _panel_on_room_double(self, mid=None):
        """房间行被双击/点击：正在共享 → 切源看他；没在共享 → 请求对方开共享。

        双击就**请求共享**是有意为之：房间里最想做的两个动作就是"看 ta"和
        "让 ta 开共享"，而"没在共享"的那一行除了请求没有别的可做。
        """
        if mid is None:
            mid, member = self._room_member_at()
        else:
            _, member = self._room_member_at_for(mid)
        if mid is None or member is None:
            return
        if member.get("sharing"):
            self._panel_watch_member(mid, member)
        else:
            self._panel_request_share_to(mid, member)

    def _panel_on_room_right(self, mid=None):
        """右键房间行：弹菜单（请求共享 / 观看）。

        Qt 下改由面板在自己的行控件上弹 `QMenu` 并发出
        `member_share_requested`；本方法保留为"按 id 直接触发同一个动作"的入口，
        避免调用方（右键菜单、双击）各写一份业务分支。
        """
        if mid is None:
            mid, member = self._room_member_at()
        else:
            _, member = self._room_member_at_for(mid)
        if mid is None or member is None:
            return
        if member.get("sharing"):
            self._panel_watch_member(mid, member)
        else:
            self._panel_request_share_to(mid, member)

    def _panel_watch_member(self, mid, member):
        """切到指定成员的流（先切活动频道，再 switch_source）。"""
        ch = self._target_channel()
        if ch is None:
            self._panel_set_status("无可用频道", error=True)
            return
        if self.channels[self.active_idx] is not ch:
            try:
                idx = self.channels.index(ch)
            except ValueError:
                return
            self.switch_channel(idx)
            self._panel_selected = idx
        if not ch.switch_source(mid):
            self._panel_set_status("切换源失败（源不可用或未连接）", error=True)
            return
        self._panel_set_status("已观看：%s" % self._describe_source(ch, mid))

    def _panel_request_share(self):
        """「请求共享」按钮：对选中成员发起请求。"""
        mid, member = self._room_member_at()
        if mid is None or member is None:
            self._panel_set_status("请先在房间里选中一个成员", error=True)
            return
        self._panel_request_share_to(mid, member)

    def _panel_request_share_to(self, mid, member):
        """向指定成员发"请开共享"（SHARE_REQUEST）。"""
        ch = self._target_channel()
        if ch is None:
            self._panel_set_status("无可用频道", error=True)
            return
        if member.get("self"):
            self._panel_set_status("这是你自己", error=True)
            return
        name = member.get("name") or mid
        ok = ch.request_share(mid)
        if not ok:
            self._panel_set_status("请求发送失败（通道未连接）", error=True)
            return
        self._panel_set_status("已请求 %s 开启共享（等他同意）" % name)

    def _panel_on_src_select(self, sid=None):
        """单击源行：仅选中（操作目标），不切换观看。

        v2.1：旧版从 `tree.selection()` 取 iid（= 行下标的字符串）；Qt 面板
        直接把源 id（"local" / "peer:N"）交给 `source_activated`，因此这里收
        源 id，语义等价于"把这一行设为操作目标"。
        """
        self._src_selected = sid

    def _panel_switch_source(self, source):
        """切到指定画面源（面板双击源行时调用）。

        与 `_panel_on_src_double` 的差别只在取源 id 的方式：旧版按行下标查
        `_src_rows`，这里由面板直接给 id。业务分支（先切活动频道再 switch_source）
        完全复用，不写第二份。
        """
        if not source or not self.channels:
            return
        ch = self._target_channel()
        if ch is None:
            self._panel_set_status("无可用频道", error=True)
            return
        # 目标频道若未在看则先切为活动频道（源切换作用于活动频道）
        if self.channels[self.active_idx] is not ch:
            try:
                idx = self.channels.index(ch)
            except ValueError:
                return
            self.switch_channel(idx)
            self._panel_selected = idx
        if not ch.switch_source(source):
            self._panel_set_status("切换源失败（源不可用或未连接）", error=True)
            return
        self._panel_set_status("已观看：%s" % self._describe_source(ch, source))
        try:
            self._panel_refresh_sources()
        except Exception:
            log.debug("切换源后刷新源列表失败", exc_info=True)

    def _panel_on_src_double(self, sid=None):
        """双击源行：先切活动频道（若目标非活动）再 switch_source。

        保留旧名（调用方/测试按名绑定），实现委托给 `_panel_switch_source`。
        """
        self._panel_switch_source(sid)

    def _panel_request_share_mid(self, mid):
        """面板请求某人开共享（`member_share_requested` 的落点）。

        面板信号带的是成员 id；空 id 表示"侧栏请求共享按钮按下但没选中成员"
        （按钮在未选中时本就是 disabled，这里只做防御）。
        """
        if not mid:
            self._panel_set_status("请先在房间里选中一个成员", error=True)
            return
        self._room_selected_mid = mid
        _, member = self._room_member_at_for(mid)
        if member is None:
            self._panel_set_status("该成员已不在房间中", error=True)
            return
        self._panel_request_share_to(mid, member)


    def _describe_source(self, ch, source):
        """把源 id 转展示文本（供状态栏/悬浮窗）。"""
        if source == "local":
            return "本地画面（%s）" % ch.name
        with ch.lock:
            for p in ch.peers:
                if p.get("id") == source:
                    return "队友 · %s" % (p.get("name") or source)
        return source

    def _panel_toggle_share(self):
        """共享按钮：开关当前目标频道的屏幕共享。

        第 60 条：set_share 可能阻塞主线程（未确认能力时 _cap_event.wait(2.0)，关闭时
        share.stop() 的 join(2.0)）→ 悬浮窗 poll/面板刷新/对话框整体冻结约 2 秒。改为在
        工作线程执行 set_share，完成后用 _post_ui 回主线程更新状态与按钮；执行期间用
        _share_toggle_busy 护栏忽略重复点击。set_share/_start_share 无 Tk 亲和，可安全离线执行。
        """
        ch = self._target_channel()
        if ch is None:
            self._panel_set_status("无可用频道", error=True)
            return
        if self._share_toggle_busy:
            return
        on = not ch.share_enabled
        self._share_toggle_busy = True
        self._panel_set_status("正在%s共享…" % ("开启" if on else "停止"))

        def work():
            try:
                ok, err = ch.set_share(on)
            except Exception as e:  # 兜底：异常不应让护栏卡死
                ok, err = False, "共享切换失败: %s" % e
            finally:
                self._share_toggle_busy = False

            def done():
                if not ok:
                    self._panel_set_status(err, error=True)
                else:
                    self._panel_set_status(
                        "已开启共享：%s" % ch.name if on else "已停止共享：%s" % ch.name)
                self._sync_share_button()
            self._post_ui(done)

        threading.Thread(target=work, name="share-toggle", daemon=True).start()

    # ---------- 面板：底部状态标签 ----------

    def _save_cfg(self, section="viewer"):
        """落盘配置；失败（另一实例持跨进程锁时 save_config fail-closed 返回 False）时
        在面板状态栏明示，返回是否成功（cfg-013，2026-09-24）。

        cfg-004 之后 save_config 会返回 False，而调用点原先无一跟进——状态栏照报
        "已保存"，设置只在本次运行内生效、重启即丢，windowed 打包下日志也看不见。
        """
        try:
            ok = save_config(self.cfg, section)
        except Exception:
            log.debug("保存配置异常", exc_info=True)
            ok = False
        if not ok:
            try:
                self._panel_set_status("保存失败：另一实例正占用配置，改动仅本次运行有效",
                                       error=True)
            except Exception:
                log.warning("viewer 配置未能写盘（另一实例持锁？）：改动仅本次运行有效")
        return ok

    def _ask_share_invite(self, ch, requester):
        """弹出"有人请你开共享"的确认框（v2.0 · P1）。

        **必须由用户点确认**——收到网络消息就自动开共享，等于让房间里任何人都
        能让本机开始采集屏幕。拒绝时不回执（host 只做单向转发，回执是 P2 的
        后续项）：请求方那边会继续显示"已请求，等他同意"，直到对方开共享
        或离线——这是可接受的降级，不引入新的协议面。
        """
        try:
            ok = messagebox.askyesno(
                APP_TITLE,
                "%s 请求你开启屏幕共享。\n\n"
                "开启后对方可以看到你的屏幕画面。\n"
                "是否开启？" % requester)
        except Exception:
            log.warning("显示开共享请求提示失败", exc_info=True)
            return
        if not ok:
            log.info("频道[%s] 拒绝了 %s 的开共享请求", ch.name, requester)
            try:
                self._panel_set_status("已拒绝 %s 的共享请求" % requester)
            except Exception:
                pass
            return
        # 走既有的开启共享路径（能力确认 → 启动上传会话），不新增上传逻辑
        ret = ch.set_share(True)
        ok, err = ret if isinstance(ret, tuple) else (False, "未知错误")
        if ok:
            try:
                self._panel_set_status("已开启共享（%s 在等你）" % requester)
            except Exception:
                pass
        else:
            try:
                self._panel_set_status("开启共享失败：%s" % (err or "未知错误"), error=True)
            except Exception:
                pass

    def _panel_set_status(self, text, error=False):
        """在面板底部状态区显示消息（错误色/正常色），3 秒后恢复默认。"""
        if self.panel is None:
            return
        try:
            self.panel.set_status(text, error)
        except Exception:
            log.debug("写入面板状态失败", exc_info=True)
        self._status_timer = _qt_timer(self.panel, 3000, self._panel_reset_status)
        self._status_after_id = True    # 语义：有恢复定时器在跑

    def _panel_reset_status(self):
        self._status_after_id = None
        self._status_timer = None
        if self.panel is None:
            return
        try:
            self.panel.set_status(self._panel_default_status_text(), False)
        except Exception:
            log.debug("恢复面板默认状态失败", exc_info=True)

    def _panel_default_status_text(self):
        base = "就绪"
        if not self._update_hint:
            return base
        # 第 9 轮：状态栏是一行（左右都有按钮挤着），只放"有新版"这一句；
        # 地址交给旁边的「下载新版」按钮，不再把整段提示拼上去。
        return base + " · " + update_check.hint_headline(self._update_hint)

    def _set_update_hint(self, msg):
        """B4（实现方案 §6）：状态栏追加更新提示（不弹窗、不打断其他临时消息）。

        第 9 轮：同时记下页面地址并让「下载新版」按钮出现；msg 为空 = 收起按钮。

        v2.1：面板补上了 `set_update_hint`（迁移期一度缺失，只剩状态栏一句话，
        用户看到"有新版"却没有入口可点）。
        """
        self._update_hint = msg or ""
        self._update_url = update_check.extract_url(self._update_hint)
        if self.panel is not None:
            try:
                self.panel.set_update_hint(self._update_hint)
            except Exception:
                log.debug("同步更新按钮失败", exc_info=True)
        if self._status_after_id is None and self.panel is not None:
            try:
                self.panel.set_status(self._panel_default_status_text(), False)
            except Exception:
                log.debug("刷新更新提示失败", exc_info=True)

    def _on_update_click(self):
        """打开 release 页面（按钮暂缺，热键/菜单若接入仍可用此入口）。"""
        url = self._update_url or update_check.release_url()
        if update_check.open_url(url):
            return
        # 剪贴板：`root.clipboard_append` → QGuiApplication.clipboard()
        try:
            from PySide6.QtGui import QGuiApplication
            QGuiApplication.clipboard().setText(url)
            self._panel_set_status("无法自动打开浏览器，下载地址已复制到剪贴板", error=True)
        except Exception as e:
            log.info("复制更新地址失败：%s", e)
            self._panel_set_status("无法打开浏览器，请手动访问 %s" % url, error=True)

    # ---------- 关于窗口 ----------

    def _show_about(self):
        """弹出「关于」对话框（产品名/版本/链接/全局热键说明）。

        v2.1：整段 tk.Toplevel 换 `ui.dialogs.AboutDialog`。旧实现在 Qt 进程里
        建 Tk 顶层窗必然失败（没有 Tcl 解释器）——而入口按钮就摆在面板 footer 上，
        点一下就是一次报错。

        热键清单仍由本类提供：它随实际注册结果变化（被显卡驱动占用的项不该
        还写在「关于」里当承诺）。
        """
        import ui.dialogs as dialogs

        dlg = dialogs.AboutDialog(
            app_name=APP_NAME,
            version=APP_VERSION,
            parent=self.panel,
            links=[("部署文档", "https://doc.natfrp.com/"),
                   ("检查新版", update_check.release_url())],
            copyright_text=APP_COPYRIGHT,
            hotkey_lines=[
                "Ctrl+Alt+X：切换鼠标穿透（穿透开启后右键菜单失效，用它恢复控制台）",
                "Ctrl+Alt+← / →：切换上一个 / 下一个频道",
                "Ctrl+Alt+↑ / ↓：切换上一个 / 下一个画面源",
                "Alt+1…9：直达对应频道（可在配置 hotkeys.direct 关闭）",
            ],
        )
        dlg.exec()

    # ---------- 账户认证 ----------

    def _credentials_dialog(self, channel_name, error_text="", default_user=""):
        """弹出登录/注册模态对话框（主线程执行）；返回 ("login"|"register", user, password) 或 None。

        第 133 条（2026-09-11）：新增 error_text / default_user 两个可选参数——
        服务端上一次的拒绝原因以红字直接写在框里，用户名预填上次尝试值。
        旧实现每次都是空白框且不显示任何原因，用户只能靠面板状态栏去猜。

        v2.1：Tk 顶层窗换 `ui.dialogs.CredentialsDialog`。返回值口径不变
        （`("login"|"register", user, password)` / None），调用方
        `_process_cred_requests` 一行不用改。取消/关闭统一返回 None——
        与旧版 `win.destroy()` 后 `result.get("value")` 为空完全一致。
        """
        import ui.dialogs as dialogs

        dlg = dialogs.CredentialsDialog(
            channel_name=channel_name,
            error_text=error_text,
            default_user=default_user,
            parent=self.panel,
        )
        picked = {}

        def _on_submit(user, password, is_register):
            picked["value"] = (Act.REGISTER if is_register else Act.LOGIN, user, password)

        dlg.submitted.connect(_on_submit)
        dlg.exec()
        return picked.get("value")

    # ---------- 首次使用向导 ----------

    def _maybe_run_wizard(self):
        """首次使用向导：无频道且服务端地址为默认值时引导填写共享端地址（同步模态）。

        v2.1：Tk 顶层窗换 `ui.dialogs.WizardDialog`。三条既有语义必须保住：
        - **跳过也要落盘**（第 44 条）：旧版点"跳过"不保存，每次启动都重弹；
        - **可粘贴邀请码**（v2.0 §P0）：`TV2:…` 自带地址与房间名，比手抄可靠；
        - `_wizard_apply` 的解析口径（每行"地址"/"名称 地址"/邀请码）原样复用。
        弹窗时机不变：仍在 `_build_ui` 之后、`_build_panel` 之前；此刻还没有面板，
        因此父窗为 None（Qt 会退化成独立顶层窗，与 Tk 版无 parent 等效）。
        """
        viewer_cfg = self.cfg["viewer"]
        if viewer_cfg.get("wizard_done"):
            return
        if viewer_cfg.get("channels"):
            return
        if (viewer_cfg.get("server_addr") or "") != "127.0.0.1:5700":
            return

        import ui.dialogs as dialogs

        dlg = dialogs.WizardDialog(parent=self.panel)

        def _confirm(text):
            added, failed = self._wizard_apply(text)
            self.cfg["viewer"]["wizard_done"] = True
            self._save_cfg()
            log.info("首次使用向导完成：新增 %d 个频道，跳过 %d 行", added, failed)

        def _skip():
            self.cfg["viewer"]["wizard_done"] = True
            self._save_cfg()
            log.info("用户跳过了首次使用向导")

        dlg.accepted_input.connect(_confirm)
        dlg.skipped.connect(_skip)
        dlg.exec()

    def _wizard_apply(self, text):
        """解析向导输入：每行"名称 地址"或"地址"，调用 add_channel 添加；返回 (新增数, 跳过行数)。

        v2.0 · P0（一键接入）：每行也可能是**邀请码**（`TV2:...`）。
        邀请码自带地址与房间名，比手工抄地址更不容易错。
        """
        added = 0
        failed = 0
        idx = 0
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            idx += 1
            name = None
            addr = line
            # 邀请码：整行就是 `TV2:...`（含 base64url 载荷，无空格）
            if line.startswith(invite.INVITE_PREFIX):
                try:
                    info = invite.parse_invite(line)
                except invite.InviteError as exc:
                    failed += 1
                    log.warning("向导跳过无效邀请码 %r：%s", line[:24], exc)
                    continue
                addr = info["addr"]
                name = info["room_name"] or info["display_name"]
            elif " " in line:
                parts = line.split(None, 1)
                name, addr = parts[0], parts[1].strip()
            if not name:
                name = "频道%d" % idx
            try:
                self.add_channel(name, addr)
                added += 1
            except ValueError as exc:
                failed += 1
                log.warning("向导跳过无效地址 %r：%s", line, exc)
        return added, failed

    # ---------- 一键诊断 ----------

    def _run_diagnostics(self):
        """一键诊断：后台线程执行各项检测，完成后回主线程展示报告。

        v2.1：诊断按钮现在住在 `PanelWindow` 上（`panel._diag_btn`），不在 ViewerApp
        上。旧实现在这里直接读 `self._diag_btn`——迁移后该属性根本不存在，点一下就是
        AttributeError，诊断一次都跑不起来。改为"取得到就禁用/复原，取不到就算了"：
        按钮只是反馈载体，拿不到不该连带诊断本身也失败。
        """
        btn = self._diag_btn()
        if btn is not None:
            try:
                btn.setEnabled(False)
                btn.setText("正在检测…")
            except Exception:
                btn = None

        def worker():
            try:
                lines = self._collect_diagnostics()
            except Exception as exc:
                log.warning("诊断过程异常：%s", exc)
                lines = ["诊断过程异常：%s" % exc]
            # 第 92 条：改走 _post_ui，退出瞬间不再调进已销毁的 Tcl 解释器。
            self._post_ui(lambda: self._show_diag_report(lines, btn))

        threading.Thread(target=worker, name="viewer-diag", daemon=True).start()

    def _diag_btn(self):
        """取面板上的「一键诊断」按钮（可能为 None：无面板 / 测试替身）。

        面板换了框架、按钮由 `PanelWindow` 自己创建，业务侧只能按控件名去找。
        返回 None 时调用方必须能继续跑——诊断本身不依赖这个按钮。
        """
        panel = getattr(self, "panel", None)
        return getattr(panel, "_diag_btn", None)

    def _collect_diagnostics(self):
        """执行诊断检测（后台线程），返回"项目 → 结果（耗时）"报告行列表。"""
        lines = []
        # 本机网络连通性（阿里 DNS）
        t0 = time.monotonic()
        try:
            s = socket.create_connection(("223.5.5.5", 53), timeout=3)
            s.close()
            ms = int((time.monotonic() - t0) * 1000)
            lines.append("本机网络（阿里 DNS 223.5.5.5）→ 通过（%dms）" % ms)
        except Exception as exc:
            lines.append("本机网络（阿里 DNS 223.5.5.5）→ 失败：%s" % exc)
        # 各频道连通性与握手
        # 第 92 条：在 _channels_lock 下取快照（list 复制），避免主线程增删频道时
        # 工作线程遍历到一半列表被改（IndexError / 报告已不存在的频道）。
        # 锁只护引用复制，循环体里的网络 I/O（3s 超时）在锁外执行，不阻塞主线程增删。
        with self._channels_lock:
            channels = list(self.channels)
        for ch in channels:
            t0 = time.monotonic()
            try:
                host, port = parse_addr(ch.addr)
                s = socket.create_connection((host, port), timeout=3)
                try:
                    client_handshake(s)
                finally:
                    s.close()
                ms = int((time.monotonic() - t0) * 1000)
                lines.append("频道[%s] %s → 通过（%dms）" % (ch.name, ch.addr, ms))
            except Exception as exc:
                lines.append("频道[%s] %s → 失败：%s" % (ch.name, ch.addr, exc))
            # 端到端延迟（RTT/2 优先，无 RTT 时回退 ts 差估算）
            eff_lat = ch.effective_latency_ms()
            if eff_lat > 0:
                lat_txt = "%d ms" % round(eff_lat)
            else:
                lat_txt = "暂无数据"
            lines.append("频道「%s」端到端延迟：%s（RTT 实测 %s）" % (
                ch.name, lat_txt,
                ("%.0f ms" % ch.round_trip_ms) if ch.round_trip_ms > 0 else "暂无"))
            p50, p95, pn = ch.latency_percentiles()
            if pn >= 10:
                lines.append("频道「%s」延迟 P50/P95（近 30s，%d 样本）：%.0f / %.0f ms"
                             "（墙钟差含时钟偏差，看相对趋势）" % (
                                 ch.name, pn, p50, p95))
            else:
                lines.append("频道「%s」延迟 P95：样本不足（近 30s 仅 %d 帧）" % (
                    ch.name, pn))
            # net-051：把"本端为什么卡"落到诊断包里——积压（排队）与丢帧（链路）
            # 指向完全不同的排查方向，混在"延迟高"一个字里会让人往错的方向查。
            # 这几项同时也是本端报给共享端的那组数（同一口径，common.FEEDBACK_FIELDS）。
            backlog = getattr(ch, "_fb_backlog_ms", 0.0)
            drop = getattr(ch, "_fb_drop_pct", 0.0)
            decode_ms = getattr(ch, "_fb_decode_avg_ms", 0.0)
            lines.append("频道「%s」质量反馈：积压 %.0f ms · 丢帧 %.2f%% · 单帧解码 %.2f ms"
                         % (ch.name, backlog, drop, decode_ms))
        # frpc 程序：同时搜索 exe 目录与 SakuraFrpLauncher 默认安装目录
        try:
            frpc_path = self.cfg["host"]["frp"].get("frpc_path", "") or "frpc.exe"
        except Exception:
            frpc_path = "frpc.exe"
        frpc_path = (frpc_path or "").strip() or "frpc.exe"
        candidates = []
        if os.path.isabs(frpc_path):
            candidates.append(frpc_path)
        else:
            candidates.append(os.path.join(exe_dir(), frpc_path))
            for alt_name in ("frpc_windows_amd64.exe", "frpc_windows_386.exe"):
                candidates.append(os.path.join(exe_dir(), alt_name))
        # app_dirs()：onedir 打包时 exe 在 <安装根>\cooppeek-viewer\，frpc.exe 通常放在安装根
        search_bases = list(app_dirs())
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "ProgramW6432"):
            base = os.environ.get(env_name)
            if base:
                search_bases.append(os.path.join(base, "SakuraFrpLauncher"))
        for base_dir in search_bases:
            for alt_name in ("frpc.exe", "frpc_windows_amd64.exe", "frpc_windows_386.exe"):
                candidates.append(os.path.join(base_dir, alt_name))
        found = None
        for candidate in candidates:
            try:
                if os.path.exists(candidate):
                    found = os.path.abspath(candidate)
                    break
            except OSError:
                continue
        if found:
            lines.append("frpc 程序 → 存在（%s）" % found)
        else:
            lines.append("frpc 程序 → 未找到（已搜索 exe 目录和 SakuraFrpLauncher 默认目录）")
        return lines

    def _show_diag_report(self, lines, btn):
        """展示诊断报告窗口（主线程）：只读文本 + 复制报告/富文本/导出 zip。

        v2.1：Tk 顶层窗换 `ui.dialogs.DiagnosticsDialog`。三处行为必须保住：
        - **纯文本与富文本分开两个按钮**（ui-051）：纯文本贴进聊天工具会折成一团；
        - **先落纯文本再追加 HTML**（旧版注释的核心教训）：只写 text/html 时，
          粘到不支持富文本的地方会是空的；
        - **导出 zip 仍走后台线程**（ui-021）：主线程同步压缩会冻结界面数秒。
        """
        # 诊断结束，把按钮从"正在检测…"恢复（旧版是在这里 configure 的）
        try:
            btn.setEnabled(True)
            btn.setText("一键诊断")
        except Exception:
            pass
        report = "\n".join(lines)

        import ui.dialogs as dialogs

        dlg = dialogs.DiagnosticsDialog(report, parent=self.panel)

        def _copy_text():
            try:
                from PySide6.QtGui import QGuiApplication

                QGuiApplication.clipboard().setText(report)
            except Exception:
                log.debug("复制诊断报告（纯文本）失败", exc_info=True)

        def _copy_rich():
            """复制富文本：纯文本与 HTML 一起写进剪贴板（ui-051）。

            Qt 的 QMimeData 天然支持多格式，一次 setMimeData 就好——不像 Tk 时代
            要两次 clipboard_append 覆盖同一份剪贴板（先纯文本再 HTML）。
            """
            try:
                from PySide6.QtCore import QMimeData
                from PySide6.QtGui import QGuiApplication

                data = QMimeData()
                data.setText(report)
                data.setHtml(dlg.rich_html())
                QGuiApplication.clipboard().setMimeData(data)
                self._panel_set_status("富文本已复制（可直接粘贴到聊天工具）")
            except Exception as e:
                log.debug("HTML 剪贴板不可用，回退纯文本：%s", e)
                _copy_text()
                self._panel_set_status("该环境下无法复制富文本，已复制纯文本", error=True)

        dlg.copy_text_requested.connect(_copy_text)
        dlg.copy_rich_requested.connect(_copy_rich)
        dlg.export_requested.connect(lambda: self._export_diag_zip(report))
        dlg.exec()

    def _export_diag_zip(self, report_text):
        """B2（第 134 条）：把脱敏配置 + 近两日日志 + 本报告打成 zip。

        ui-021（2026-09-20）：ui-008 的修复只做在共享端——`host_ui.py` 已把压缩放进
        `diag-export` 工作线程并加了 `_diag_exporting` 重入守卫，该函数自己的注释就
        写着理由（"主线程同步压缩，界面冻结数秒"）。观看端同一条链路旧写法仍由
        Toplevel 按钮 command= 直接调用：`build_report_zip()` 在 Tk 主线程内读完
        recent_log_files()（默认近 2 天）并整体 DEFLATE，期间 poll、面板刷新、
        `_drain_ui_queue` 全停；症状是"点了没反应、界面卡几秒"而非报错。
        另外 `data_dir()` 为 None 时旧写法会把 TypeError 转成"导出失败：expected str…"
        这种无法排查的文案。
        """
        if getattr(self, "_diag_exporting", False):
            messagebox.showinfo(APP_TITLE, "上一次诊断包仍在导出中，请稍候",
                                parent=self.panel)
            return
        base_dir = data_dir()
        if not base_dir:
            messagebox.showwarning(APP_TITLE, "找不到可写的数据目录，无法导出诊断包",
                                   parent=self.panel)
            return
        logs_dir = os.path.join(base_dir, "logs")
        self._diag_exporting = True

        def _done(path, err):
            # 工作线程不得直接碰控件：结果统一投回主线程（第 108 条口径）
            def _apply():
                self._diag_exporting = False
                try:
                    if err is not None:
                        raise err
                    try:
                        # v2.1：`panel.clipboard_clear/append` 是 Tk 的方法，QWidget
                        # 没有。剪贴板统一走 QGuiApplication。
                        from PySide6.QtGui import QGuiApplication

                        QGuiApplication.clipboard().setText(report_text)
                    except Exception:
                        pass
                    messagebox.showinfo(
                        "导出成功",
                        "诊断包已保存到：\n%s\n\n配置中的 token/密码已自动脱敏；"
                        "日志仍可能包含 IP、地址等信息，请只发给信任的支持者。" % path,
                        parent=self.panel)
                except Exception as e:
                    log.warning("诊断包导出失败: %s", e)
                    messagebox.showerror("导出失败", "诊断包导出失败：%s" % e,
                                         parent=self.panel)
            try:
                self._post_ui(_apply)
            except Exception:
                self._diag_exporting = False

        def _work():
            try:
                path = diag.build_report_zip(logs_dir, config=self.cfg,
                                             logs_dir=logs_dir,
                                             extra_text=report_text,
                                             pid=os.getpid())
            except Exception as e:
                _done(None, e)
                return
            _done(path, None)

        threading.Thread(target=_work, name="diag-export", daemon=True).start()

    # ---------- 面板：设置项回调 ----------

    def _on_display_width(self, v):
        val = max(WIDTH_MIN, min(WIDTH_MAX, int(float(v))))
        if self.panel is not None:
            try:
                self.panel.set_width_value(val)
            except Exception:
                log.debug("回写宽度滑块失败", exc_info=True)
        self.set_display_width(val)

    def _on_alpha(self, v):
        val = max(ALPHA_MIN * 100.0, min(ALPHA_MAX * 100.0, float(v)))
        if self.panel is not None:
            try:
                self.panel.set_alpha_value(val / 100.0)
            except Exception:
                log.debug("回写透明度滑块失败", exc_info=True)
        self.set_alpha(val / 100.0)

    def _on_layout_preset(self, key):
        """布局预设按钮（第 9 轮）：按屏幕宽度夹紧后应用，并把两个滑块同步到新值。"""
        screen_w = None
        try:
            from PySide6.QtGui import QGuiApplication
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                screen_w = screen.availableGeometry().width()
        except Exception:
            log.debug("读取屏幕宽度失败", exc_info=True)
        if not self.apply_layout_preset(key, screen_w=screen_w):
            return
        # 滑块同步必须在 blockSignals 内完成（set_width_value/set_alpha_value 内部已
        # 屏蔽信号），否则 setValue 会再发一次 width_changed/alpha_changed，
        # 形成"点预设→滑块回调→再设宽度"的回环。
        if self.panel is not None:
            try:
                self.panel.set_width_value(self.display_width)
                self.panel.set_alpha_value(self.alpha)
            except Exception as e:
                log.debug("同步布局滑块失败：%s", e)
        self._panel_set_status("已切换到布局：%s" % LAYOUT_PRESETS[key][0])

    def _on_click_through(self, enabled=None):
        """面板"鼠标穿透"勾选变化。

        v2.1：旧版从 ttk Checkbutton 的 `_click_var` 读值；Qt 面板的信号
        `click_through_toggled(bool)` 已直接带布尔值，因此收参数。无参调用
        （旧调用点按名绑定）时取反当前值，保持"切换"语义。
        """
        self.set_click_through(not self.click_through if enabled is None else bool(enabled))

    def _on_panel_topmost(self, enabled=None):
        """面板"置顶"勾选变化（同上：Qt 信号已带布尔值）。"""
        self.set_panel_topmost(not self.panel_topmost if enabled is None else bool(enabled))

    def _get_hwnd(self):
        """取悬浮窗顶层 HWND（鼠标穿透的 win32 样式要靠它下发）。

        v2.1：`win32gui.GetParent(root.winfo_id())` → `overlay.winId()`。
        Qt 返回的就是原生 HWND；拿不到时返回 None，`apply_click_through` 直接返回。
        """
        if self.windows is None:
            return None
        try:
            hwnd = int(self.windows.overlay.winId())
            return hwnd or None
        except Exception:
            log.debug("获取悬浮窗 HWND 失败", exc_info=True)
            return None

    def _position_top_right(self):
        """把悬浮窗定位到屏幕右上角，并让面板重新让位。

        v2.1：几何计算全部搬进 `OverlayWindow.position_top_right`——ui-014 的
        "窗口宽 / 画面请求宽 / 状态叠加行请求宽取最大"、多屏（`screenAt`）都在那里。
        这里只做两件业务侧的事：记录用于面板让位的 `_float_left`、触发让位。
        """
        wins = getattr(self, "windows", None)
        if wins is None:
            return
        try:
            wins.overlay.position_top_right()
        except Exception:
            log.debug("悬浮窗贴右上角失败", exc_info=True)
        try:
            self._float_left = int(wins.overlay.x())
        except Exception:
            self._float_left = None
        # 面板与悬浮窗同为 topmost，且面板 z 序在上——两者一旦重叠，面板就会把小窗里的
        # 对方画面盖掉（启动即发生）。悬浮窗尺寸一变就重新让位。
        self._position_panel_left_of(self._float_left)

    #: 面板自动定位参数：与悬浮窗左缘的水平间隙、贴顶 y、屏内边距、可用最小宽度
    _PANEL_GAP = 20
    _PANEL_Y = 60
    _PANEL_MARGIN = 10
    _PANEL_MIN_W = 320

    def _float_max_height(self):
        """悬浮窗画面允许的最大高度（ui-043）：屏高减去边距与任务栏余量。

        v2.1：问 `OverlayWindow.float_max_height`（它按**当前屏**的
        `availableGeometry` 算，多屏下比旧的 `winfo_screenheight()` 准）。
        拿不到窗口时返回宽松上限，不阻断绘制。
        """
        if self.windows is None:
            return 10000
        try:
            return int(self.windows.overlay.float_max_height())
        except Exception:
            log.debug("读取悬浮窗最大高度失败", exc_info=True)
            return 10000

    def _float_rect(self):
        """悬浮窗当前屏幕矩形 (left, top, right, bottom)；尺寸未知时返回 None。

        v2.1：委托 `OverlayWindow.float_rect`——几何直接来自 `geometry()`，
        不再需要"请求宽与当前宽取最大"来绕过 map 前 winfo_width()=0 的问题。
        """
        if self.windows is None:
            return None
        try:
            return self.windows.overlay.float_rect()
        except Exception:
            log.debug("读取悬浮窗矩形失败", exc_info=True)
            return None

    def _panel_layout(self, panel, float_left):
        """计算面板目标位置，返回 (x, y)；拿不到尺寸时返回 (None, None)。

        保留 G1/G2 的核心意图（面板不许盖住小窗、不许越出屏幕）：
          ① 横向放得下 → 贴在悬浮窗左侧保 `_PANEL_GAP` 间隙；
          ② 放不下 → 先试"纵向躲到小窗下方"（横向仍可重叠，但纵向不相交，
             鼠标点得到小窗）；仍放不下才贴屏幕左缘；
          ③ y 钳进屏内，保证底部 footer 的退出/诊断按钮可见。

        v2.1 订正：迁移过程里 ② 一度只剩"贴屏幕左缘"——窄屏下（可用宽度 < 面板宽）
        面板会**盖住悬浮窗**，用户点不到小窗，也就没法再拖它。旧版有"躲到下方"
        这一层，依赖的是悬浮窗的**实际**矩形，而 `_float_rect()` 在 Qt 下已经
        直接给出 `(left, top, right, bottom)`，所以这层可以、也应当保留。
        """
        if panel is None:
            return None, None
        reqw = reqh = 0
        try:
            # 必须优先用**实际**尺寸，不能一律用 sizeHint()。
            #
            # 实测（2026-11-13 真实窗口验收）：面板构造时 resize(880, 560)，而
            # sizeHint() 只有 554×376（无布局约束时 Qt 按最小建议尺寸给）。拿后者
            # 算 y，`y + reqh > 屏底` 永远不成立 → 不做上钳；可面板真实高 560，
            # 上沿就被推出屏幕外（用户看到标题栏被切掉、下沿贴到屏底）。
            # 窗口已显示时 width()/height() 就是屏幕上的真实占用，这才是要用的数。
            real_w, real_h = panel.width(), panel.height()
            # 只认真正的数字：Mock/替身会返回可调用对象，int() 也能"成功"并给出
            # 一个荒谬的大数（实测 2862），用它算位置比不用更糟。
            if isinstance(real_w, int) and isinstance(real_h, int):
                reqw, reqh = real_w, real_h
        except Exception:
            reqw = reqh = 0
        if reqw <= 0 or reqh <= 0:
            # 尚未 show（宽高还是 0）或拿不到真实尺寸（测试替身）：退回 sizeHint。
            # 它是"最小可用尺寸"，用来算钳制位置偏保守，但总好过不动。
            try:
                reqw = int(panel.sizeHint().width())
                reqh = int(panel.sizeHint().height())
            except Exception:
                return None, None
        screen = self._panel_screen()
        if screen is None:
            return None, None
        margin = self._PANEL_MARGIN
        avail = max(0, int(float_left) - self._PANEL_GAP)
        x = (avail - reqw) if reqw <= avail else screen.left()
        x = max(screen.left(), min(int(x), screen.right() - reqw))
        y = self._PANEL_Y
        # ② 横向放不下：面板右缘已经越过悬浮窗左缘 → 改从纵向避开
        float_rect = self._float_rect()
        if float_rect is not None and reqw > avail and reqh > 0:
            _fl, _ft, fr, fb = float_rect
            below = int(fb) + self._PANEL_GAP
            if below + reqh <= screen.bottom() - margin:
                # 小窗下方放得下：横向不再计较，纵向确保不相交
                y = max(screen.top() + margin, below)
        if reqh > 0 and y + reqh > screen.bottom() - margin:
            y = max(screen.top() + margin, screen.bottom() - reqh - margin)
        return x, y

    def _panel_screen(self):
        """面板所在屏幕的可用区域；取不到返回 None。"""
        try:
            from PySide6.QtGui import QGuiApplication
            panel = self.panel
            screen = panel.screen() if panel is not None else None
            screen = screen or QGuiApplication.primaryScreen()
            return screen.availableGeometry() if screen is not None else None
        except Exception:
            log.debug("读取屏幕可用区域失败", exc_info=True)
            return None

    def _panel_geom_unchanged(self, xy):
        """面板目标位置与当前实际位置是否已一致（ui-042 的跳过判据）。

        Qt 下不再需要"位置串 + 宽高"两段比：`move()` 只改位置，宽高由布局决定。
        判据收敛为"目标与当前 x/y 都在 5px 容差内"，与旧版 `_panel_user_moved`
        的 5px 口径一致。
        """
        panel = getattr(self, "panel", None)
        if panel is None or xy is None:
            return True
        try:
            return (abs(panel.x() - int(xy[0])) <= 5
                    and abs(panel.y() - int(xy[1])) <= 5)
        except Exception:
            return True

    def _remember_panel_geom(self):
        """记录本次下发的面板位置（下一拍比对用）。"""
        panel = getattr(self, "panel", None)
        if panel is None:
            self._panel_auto_xy = None
            return
        try:
            self._panel_auto_xy = (int(panel.x()), int(panel.y()))
        except Exception:
            self._panel_auto_xy = None

    def _on_panel_configure(self, size=None):
        """面板尺寸变化时重新让位。

        v2.1：旧版绑在 Tk 的 `<Configure>` 事件上（参数是事件对象）。Qt 侧没有
        对应回调注册点（`ui/` 不在本轮改动范围），因此本方法改为**由本类的
        刷新链按需调用**：`_panel_refresh_list` 每 500ms 会走到 `_position_panel_left_of`，
        尺寸变化在那里自然被感知；这里保留入口以便显式触发（传 (w, h) 或不传）。
        只对**尺寸**变化重排——位置变化不重排，避免与用户拖动互相触发。
        """
        if getattr(self, "_panel_user_moved", False):
            return
        if size is None:
            try:
                size = (self.panel.width(), self.panel.height())
            except Exception:
                return
        size = (int(size[0]), int(size[1]))
        if size == getattr(self, "_panel_last_size", None):
            return
        self._panel_last_size = size
        self._position_panel_left_of()

    def _position_panel_left_of(self, float_left=None):
        """把控制台面板放到悬浮窗左侧（留 `_PANEL_GAP` 间隙），避免遮挡小窗画面。

        旧实现按屏幕右缘内缩 40px 定位（`screenwidth - panel_reqwidth - 40`），完全
        没算悬浮窗宽度（160~960px + 10px 边距）——而面板 z 序在悬浮窗之上，启动后
        小窗几乎整块被面板压住，对方屏幕只能看到露在面板上方的一条。

        保留三个不变量：
        - 优先贴在悬浮窗左边；
        - 用户手动拖过面板后不再自动挪动（尊重手动摆放）；
        - 面板隐藏期间照常跟随，`_panel_show` 即复位。

        Qt 侧落地：位置计算在 `_panel_layout`，实际移动是 `panel.move(x, y)`。
        "用户是否手动挪过"改由**位置突变检测**判定（见下）——`ui/` 面板没有暴露
        `movedByUser` 之类的接口，不能凭空假设它存在。
        """
        panel = getattr(self, "panel", None)
        if panel is None or getattr(self, "_panel_user_moved", False):
            return
        try:
            # 位置突变检测：上轮我们下发过 auto_xy，本轮若实际位置偏离它 >5px
            # 且面板可见，只能是用户拖动的（本类所有 move 都会同步更新 auto_xy）。
            auto = getattr(self, "_panel_auto_xy", None)
            if auto is not None and panel.isVisible():
                try:
                    if (abs(panel.x() - auto[0]) > 5
                            or abs(panel.y() - auto[1]) > 5):
                        self._panel_user_moved = True   # 用户手动挪过：不再自动跟随
                        return
                except Exception:
                    pass
            if float_left is None:
                float_left = getattr(self, "_float_left", None)
            if float_left is None:
                return          # 悬浮窗尚未定位（_build_ui 之前），本轮不动面板
            xy = self._panel_layout(panel, float_left)
            if xy is None:
                return
            if self._panel_geom_unchanged(xy):
                # ui-042：位置未变即跳过 move()（状态文本一变就走本函数，
                # 与解码/贴图抢主线程时，多余的窗口移动会明显掉帧）。
                self._panel_auto_xy = xy
                return
            self._panel_auto_xy = xy
            panel.move(int(xy[0]), int(xy[1]))
            self._remember_panel_geom()
        except Exception:
            log.debug("面板定位失败", exc_info=True)

    def _process_cred_requests(self):
        """主线程：处理认证对话框请求队列（接收线程只入队，由主线程直接建窗以避免
        跨线程建模态对话框导致的键盘输入无法到达问题）。每次只处理一个请求。"""
        # 第 93 条：_cred_busy 强制"每次只一个"——_credentials_dialog 的 wait_window 会开
        # 嵌套主循环，poll 的 after(15) 在嵌套期间照常触发本函数；若无此互斥，第二个频道
        # 的请求会在第一个模态框上再叠一个。忙时直接返回，请求留在队列里待空闲再处理。
        if self._cred_busy:
            return
        try:
            ch, done, box = self._cred_requests.get_nowait()
        except queue.Empty:
            return
        # 第 108 条（B15）：丢弃陈旧请求——等待者已超时（done 已置位）或频道已被删除时，
        # 再弹一个模态框只会打扰用户，且结果写进无人等待的 box。删除频道的情况顺手
        # 置位 done，让接收线程立刻从 done.wait(120) 返回。
        if done.is_set():
            return
        channels = getattr(self, "channels", None)
        if channels is not None and ch not in channels:
            box["result"] = {"error": RuntimeError("频道已删除")}
            done.set()
            return
        self._cred_busy = True
        result = {}
        # 第 133 条：把服务端上一次的拒绝原因与上次尝试的用户名带进登录框（红字+预填）。
        # 读后即清：同一条原因只提示一次，避免用户改用新账号时还看到旧报错。
        error_text = getattr(ch, "_auth_error_text", "") or ""
        default_user = getattr(ch, "_last_auth_user", "") or ""
        if not isinstance(error_text, str):      # 测试替身（MagicMock）容错
            error_text = ""
        if not isinstance(default_user, str):
            default_user = ""
        try:
            ch._auth_error_text = ""
        except Exception:
            pass
        try:
            result["value"] = self._credentials_dialog(ch.name, error_text, default_user)
        except Exception as e:
            result["error"] = e
        finally:
            self._cred_busy = False
        # 结果写进本请求专属 box（非频道共享槽），与 done 配对，杜绝跨请求串结果。
        box["result"] = result
        done.set()

    def _sync_hotkey_notice_once(self):
        """poll 首次拿到注册结果时上屏（覆盖 _post_ui 在 mainloop ready 前丢弃的窗口）。"""
        if getattr(self, "_hotkey_notice_synced", False):
            return
        if not self._hotkey_registered and not self._hotkey_failed:
            return  # 热键线程尚未完成注册
        self._hotkey_notice_synced = True
        try:
            self._notify_hotkey_result(
                list(self._hotkey_registered), list(self._hotkey_failed))
        except Exception:
            pass

    def _check_share_sessions(self):
        """B8：周期性检查各频道的共享会话是否已自行终止（主线程，最长 0.5 秒一次）。

        原实现只在收到 cap/peers 或重连时才有机会发现会话已死（`_maybe_resume_share`）；
        连接保持期间不再检查，于是"共享者以为还在共享、对端挂着死源"可以持续到用户手动
        点一下。这里把"会话已死"从"等下一次 cap/peers"变成"最长一个刷新周期内自愈"。
        """
        now = time.monotonic()
        if now - getattr(self, "_share_alive_check_at", 0.0) < 0.5:
            return
        self._share_alive_check_at = now
        for ch in list(self.channels):
            try:
                ch.check_share_alive()
            except Exception:
                pass

    _POLL_BACKOFF_MS = (15, 33, 50)  # A4 §3.2：空闲退避序列，50ms 封顶

    def _sync_poll_interval(self):
        """把 `_poll_idle_ms` 落到 `Poller` 的定时器上（A4 §3.2 空闲退避）。

        v2.1 之前退避是靠"下一次 `root.after(self._poll_idle_ms, ...)`"隐含生效；
        Qt 的 QTimer 是固定间隔，必须显式 `setInterval`，否则 `_poll_idle_ms`
        只是个没人读的数——退避在 Qt 下会静默失效（每 15ms 照跑）。
        """
        poller = getattr(self, "_poller", None)
        if poller is None:
            return
        try:
            poller.set_idle_interval(self._poll_idle_ms)
        except Exception:
            log.debug("设置 poll 间隔失败", exc_info=True)

    def poll(self):
        """主循环轮询：检查活动频道是否有新帧（A4 §3.2 后退避到 15/33/50ms）。

        v2.1：由 `Poller.tick`（QTimer，15ms 起）驱动，取代 `root.after`。
        因此本方法**不再自己排下一次**——旧版"先重排再处理"的写法是为了绕过
        `wait_window` 嵌套循环期间定时器停摆的问题；Qt 的模态对话框
        （`QDialog.exec()`）跑的是同一个事件循环，`Poller` 的 QTimer 照常触发，
        不需要提前重排，也不会形成定时器风暴。
        """
        if not self.running:
            return
        try:
            self._poll_once()
        finally:
            # 退避结果必须回写到 QTimer，否则 `_poll_idle_ms` 只是个数（见 _sync_poll_interval）
            self._sync_poll_interval()

    def _poll_once(self):
        """单次轮询主体（异常由 `poll` 的 finally 兜住并续跑）。"""
        self._drain_ui_queue()          # 第 108 条（B14）：执行工作线程投递的 UI 回调
        self._sync_hotkey_notice_once()  # 热键注册结果若在 ready 前被丢弃，这里补上屏
        self._process_cred_requests()
        self._check_share_sessions()    # B8：共享会话自行终止时自愈（最长 0.5 秒一次）
        if not self.channels:
            self._show_text("无频道")
            self._poll_idle_ms = 15     # 无频道时需保持灵敏（可能随时添加/连接）
            return
        channel = self.channels[self.active_idx]
        with channel.lock:
            serial = channel.frame_serial
        status = channel.status
        # ui-002：判据加入状态维度——状态跃迁（断开/重连/认证）即使序列号未变
        # 也必须重绘，否则"已断开，正在重连…"永不可达
        if (self._last_channel_idx == self.active_idx
                and self._last_frame_serial == serial
                and getattr(self, "_last_channel_status", None) == status):
            # 没有新帧：只更新叠加状态，避免反复复制/缩放/绘制同一画面
            self._update_status_overlay()
            # A4 §3.2：仅"已连上且画面静止"才退避；连接中/重连/认证等状态下一拍
            # 可能出现文本或画面变化，保持 15ms 不放大。
            if status == "receiving":
                try:
                    i = self._POLL_BACKOFF_MS.index(self._poll_idle_ms)
                except ValueError:
                    i = 0
                self._poll_idle_ms = self._POLL_BACKOFF_MS[
                    min(i + 1, len(self._POLL_BACKOFF_MS) - 1)]
            else:
                self._poll_idle_ms = 15
            return
        self._poll_idle_ms = 15         # 收到新帧（或切源）即重置，保证收帧灵敏
        frame = None
        with channel.lock:
            if channel.last_frame is not None:
                # 第 105 条（B5）：只取引用，不再 copy()。last_frame 永远整体替换、
                # 从不原地修改（_store_frame 赋新数组、switch_source 置 None），
                # 而下方 cvtColor/Image.fromarray 都只读；1080p 下每帧省 ~6MB 拷贝，
                # 也缩短了持锁时间（接收线程 _store_frame 等的是同一把锁）。
                frame = channel.last_frame
        self._last_channel_status = status
        # ui-002：仅连接态才贴帧。断开/认证/连接中的旧缓存帧（如新路径未作废）
        # 一律让位给状态文字，避免把断线显示成"画面卡住"
        if frame is not None and status == "receiving":
            self._show_frame(frame, serial)
        else:
            self.has_frame = False
            if channel.status == "disconnected":
                self._show_text("已断开，正在重连…")
            elif channel.status == "auth":
                # 第 104 条（B10）：显示具体原因（密码错/撞名/取消/通信失败），
                # 而不是统一的"需要登录"——auth_msg 原来只写不读，用户无从判断。
                self._show_text(channel.auth_msg or "需要登录")
            else:
                self._show_text("连接中…")
            # ui-029（2026-09-20）：纯文字分支也要落账本轮看到的 serial。
            # 旧实现只在 `_show_frame` 成功贴图时写 `_last_frame_serial`，而
            # `_invalidate_media` 每次状态跃迁都额外 bump 一次 serial → 断线态下
            # "序列号未变"早退条件恒不成立，A4 §3.2 设计的 15→33→50ms 空闲退避在
            # "host 离线/正在重连"这一常态下完全失效，每 15ms 做两次
            # `_update_status_overlay` 加多次跨线程取锁（host 关机后长期挂机可观测）。
            self._last_frame_serial = serial
            self._last_channel_idx = self.active_idx
            self._last_channel_status = status

    def _refresh_overlay(self):
        """切换频道后立即刷新悬浮窗（不等待下一个 poll 周期）。"""
        if not self.channels:
            return
        # 切换后强制重绘一次，避免沿用上一频道的帧缓存判断
        self._last_channel_idx = -1
        self._last_frame_serial = -1
        self._last_channel_status = None
        self._poll_idle_ms = 15  # A4 §3.2：切源后恢复灵敏轮询
        channel = self.channels[self.active_idx]
        frame = None
        serial = 0
        with channel.lock:
            serial = channel.frame_serial
            if channel.last_frame is not None:
                frame = channel.last_frame   # 第 105 条（B5）：只取引用，无需拷贝
        if frame is not None:
            self._show_frame(frame, serial)
        elif channel.status == "disconnected":
            self._show_text("已断开，正在重连…")
        elif channel.status == "auth":
            self._show_text(channel.auth_msg or "需要登录")
        else:
            self._show_text("连接中…")

    def _update_status_overlay(self):
        """刷新悬浮窗状态叠加：帧率/延迟，MultiView 下追加观看源名。

        第 98 条：poll 每 15ms + 每帧都会调本函数，文本多数周期不变；未变时跳过
        下发。判据（`_last_status_text`）留在本类，写入交给
        `OverlayWindow.update_status_overlay`（它内部还有一层"未变即返回"）。
        ui-031 的重定位也在那里：文本变长会改变窗口宽高，必须重新贴边，否则
        叠加行变宽时窗口被推出右缘且不再修正。
        """
        if self.status_overlay is None:
            return
        text = "-"
        if self.channels and 0 <= self.active_idx < len(self.channels):
            ch = self.channels[self.active_idx]
            fps_txt = "%dfps" % round(ch.fps) if ch.fps > 0 else "-"
            lat = ch.effective_latency_ms()
            lat_txt = "%dms" % round(lat) if lat > 0 else "-"
            p95 = ch.latency_percentiles()[1]
            if p95 > 0:
                lat_txt = "%s·P95 %dms" % (lat_txt, round(p95))
            text = "%s · %s" % (fps_txt, lat_txt)
            with ch.lock:
                src = ch.watch_source
            if src != "local":
                text += " · 源:%s" % self._describe_source(ch, src)
            # net-051（v2.5）：把"本端正在排队/丢帧"如实摆出来。共享端拿到的是
            # 同一组数（走 FEEDBACK 上报），这边摆出来是为了让用户不必等对方
            # 排查——"我这边卡"到底是网络差还是本机解码慢，看这行就能分一半。
            bl = getattr(ch, "_fb_backlog_ms", 0.0)
            if bl >= _FB_DISPLAY_BACKLOG_MS:
                text += " · 积压 %dms" % round(bl)
            dp = getattr(ch, "_fb_drop_pct", 0.0)
            if dp >= _FB_DISPLAY_DROP_PCT:
                text += " · 丢帧 %.1f%%" % dp
        if text == self._last_status_text:
            return
        self._last_status_text = text
        if self.windows is not None:
            try:
                self.windows.overlay.update_status_overlay(text)
            except Exception:
                log.debug("更新状态叠加失败", exc_info=True)
                return
        else:
            try:
                self.status_overlay.setText(text)
            except Exception:
                return
        # ui-031：ui-014 只把宽度来源改成"含叠加行"，没改**触发条件**——收帧态下
        # 这里改了文本却不重定位，而 _show_frame 的重排仍被 size_key 缓存挡死。
        # 于是 display_width 拖到 160、队友名或 P95 变长使叠加行宽于画面时，
        # 悬浮窗照旧被推出右缘且不再修正。
        if not self.user_moved_now():
            self._position_top_right()

    def user_moved_now(self):
        """用户是否已手动摆放悬浮窗（唯一判据：overlay 的真实状态）。

        v2.1 之前本类有个 `self.user_moved` 字段，由 Tk 的 `_on_drag_move` 置位。
        Qt 的拖动处理在 `OverlayWindow` 内部，那里的 `_user_moved` 才是真值——
        两边各存一份的后果是：用户拖动后，`_show_frame`/`_update_status_overlay`
        仍按本类那份（False）判断，把窗口吸回右上角，用户拖不动。
        因此这里统一向 overlay 询问，本类字段只作为"没有窗口时的兜底"。
        """
        if self.windows is not None:
            try:
                return bool(self.windows.overlay.user_moved())
            except Exception:
                log.debug("读取用户拖动标记失败", exc_info=True)
        return bool(getattr(self, "user_moved", False))

    def _show_frame(self, frame_bgr, serial=None):
        """显示一帧 BGR 画面；返回是否绘制成功。

        v2.1：缩放/转换/贴图与 ui-012（失败节流）、ui-043（竖长画面按屏高收窄）、
        第 98 条（尺寸未变跳过重定位）全部搬进 `OverlayWindow.show_frame`。
        本方法只保留两件业务侧的事：
        1. 先刷新状态叠加行（帧率/延迟要在贴图前算好，ui-014/ui-031 的宽度口径
           依赖它）；
        2. 绘制成功后落账 `serial`/`active_idx`，供 poll 跳过重复帧。

        注意 `_last_pos_size` 的记账也已迁走：窗口位置只取决于尺寸，而尺寸由
        overlay 自己算，本类再记一份只会两边漂移。`_show_text` 仍会作废它
        （通过 overlay 的公开方法），保持"文字→画面"切换后必定重新定位。
        """
        if self.label is None:
            return False
        self._update_status_overlay()
        if self.windows is None:
            return False
        ok = False
        try:
            ok = bool(self.windows.overlay.show_frame(frame_bgr))
        except Exception as e:
            # ui-012 的双层保护：overlay 内部已有节流，这里再兜一层是为了
            # "连 overlay 都抛了"（例如窗口已销毁）时本类不炸。
            self._note_draw_failure(e)
            return False
        if not ok:
            return False
        self.has_frame = True
        self._last_text = None
        if serial is not None:
            self._last_frame_serial = serial
            self._last_channel_idx = self.active_idx
        return True

    def _note_draw_failure(self, exc):
        """ui-012：首帧全量 traceback，之后每 10 秒汇总一条。

        与 `OverlayWindow._note_draw_failure` 同口径，但状态属于本类（overlay 那份
        只统计它自己内部的失败）。两处都节流，是因为失败可能发生在任一层。
        """
        now_f = time.monotonic()
        self._draw_fails += 1
        if self._draw_fails == 1:
            log.warning("画面绘制失败，跳过该帧: %s", exc, exc_info=True)
            self._draw_fail_warn_at = now_f
        elif now_f - self._draw_fail_warn_at >= 10.0:
            log.warning("画面绘制持续失败（近 10 秒 %d 次），最近错误: %s",
                        self._draw_fails - 1, exc)
            self._draw_fail_warn_at = now_f
            self._draw_fails = 1

    def _show_text(self, text):
        """显示占位文字（前缀产品名）；文字与画面状态均未变化时跳过。

        v2.1：`label.configure(image="", text=...)` → `OverlayWindow.show_text`
        （它 `setPixmap(QPixmap())` 清图再 `setText`）。旧版第 102 条的 Tk 陷阱
        （`image=None` 被 `_options()` 丢弃，导致只显示旧画面、文字永不出现）
        在 Qt 下不存在——`QPixmap()` 是有效的空图，会被真正写进去。

        第 98 条：切到文字占位后窗口尺寸改变，必须作废尺寸定位缓存，
        使下一帧画面恢复时必定重新定位（否则沿用照片尺寸的旧位置而错位）。
        """
        if self.label is None:
            return
        self._update_status_overlay()
        text = "%s · %s" % (APP_TITLE, text)
        if not self.has_frame and self._last_text == text:
            return
        self.has_frame = False
        self._last_text = text
        if self.windows is not None:
            try:
                self.windows.overlay.show_text(text)
            except Exception:
                log.debug("写入占位文字失败", exc_info=True)
                return
        else:
            try:
                self.label.setText(text)
            except Exception:
                return
        self._photo = None  # 已脱离图像，可释放引用
        # 第 98 条：作废尺寸定位缓存，下一帧画面恢复时必定重新定位。
        # 本类这份用于语义表达与既有测试的源码断言；真正参与决策的是 overlay
        # 内部那份——`ui/` 未暴露作废入口（只能在 `show_text` 之外改它），
        # 因此这里直接置空该字段。这是已知的越界写私有属性，已在交付说明中列出。
        self._last_pos_size = None
        try:
            self.windows.overlay._last_pos_size = None
        except Exception:
            log.debug("作废 overlay 尺寸缓存失败", exc_info=True)
        if not self.user_moved_now():
            self._position_top_right()

    # ---------- 交互 ----------

    def _on_right_click(self, event=None):
        """弹出悬浮窗右键菜单（鼠标穿透时收不到，与旧版一致）。

        v2.1：`tk.Menu.tk_popup(x_root, y_root)` → `QMenu.exec(global_pos)`。
        `event` 可为 None（由 `customContextMenuRequested` 直接传坐标进来时
        用鼠标当前位置）。
        """
        if self.menu is None:
            return
        try:
            from PySide6.QtGui import QCursor
            pos = QCursor.pos()
            if event is not None and hasattr(event, "globalPos"):
                pos = event.globalPos()
            self.menu.exec(pos)
        except Exception:
            log.debug("弹出右键菜单失败", exc_info=True)

    def _on_drag_start(self, event=None):
        """拖动开始——**v2.1 起由 OverlayWindow 自己处理**（见其 mousePressEvent）。

        保留本方法名与"记录按下点、不立即置 user_moved"的语义说明：
        item 43 的教训是"单击即视为挪动"会永久关掉自动贴边，因此真实的
        `_user_moved` 置位只在 OverlayWindow.mouseReleaseEvent 里、且仅在
        窗口真的移动过时发生。Tk 的 bind 已不存在，这里只同步本地偏移，
        以便外部若仍按旧协议调用也能得到合理结果。
        """
        try:
            origin = event.globalPosition().toPoint() if event is not None else None
        except Exception:
            origin = None
        if origin is None:
            self.drag_offset = None
            self._drag_start_root = None
            return
        self._drag_start_root = (origin.x(), origin.y())
        try:
            win = self.windows.overlay.pos() if self.windows is not None else None
        except Exception:
            win = None
        if win is None:
            self.drag_offset = None
            return
        self.drag_offset = (origin.x() - win.x(), origin.y() - win.y())

    def _on_drag_move(self, event=None):
        """拖动中——**v2.1 起由 OverlayWindow.mouseMoveEvent 处理**。

        这里只保留"把 user_moved 同步到本类"的桥接：旧版 `user_moved` 是本类的
        字段，而 Qt 侧真实状态在 `OverlayWindow._user_moved`。两者必须一致，
        否则 `_update_status_overlay`/`_show_frame` 的"用户已手动摆放、不再贴边"
        判断会与窗口实际行为矛盾。
        """
        if self.windows is None:
            return
        try:
            self.user_moved = bool(self.windows.overlay.user_moved())
        except Exception:
            log.debug("同步 user_moved 失败", exc_info=True)

    def toggle_click_through(self):
        """切换鼠标穿透（右键菜单 / Ctrl+Alt+X 热键）。

        v2.1：旧版除了改 win32 样式，还要把面板 ttk Checkbutton 的 `_click_var`
        回写成新值（ui-028：热键路径只改标志位会留下"界面显示已勾选、实际不穿透"
        的空操作）。Qt 面板的勾选状态由面板自己维护，且 `click_through_toggled(bool)`
        是**单向**信号（面板→业务），业务侧改值时面板不会自动跟随。

        现状（如实记录）：新面板没有暴露"按代码设置勾选态"的接口，因此热键切换后
        面板上的勾选框会停留在旧值。功能本身正确（穿透真的切了），但界面回显不
        一致——这是能力缺口，已在交付说明里列为遗留项。
        """
        self.click_through = not self.click_through
        self.apply_click_through()
        self.cfg["viewer"]["click_through"] = self.click_through
        self._schedule_save()  # 第 64 条：去抖落盘，穿透切换的 win32 效果仍即时
        if self.click_through:
            log.info("鼠标穿透已开启，按 Ctrl+Alt+X 可关闭")
        else:
            log.info("鼠标穿透已关闭，可拖动窗口，右键菜单/Esc 可用")

    def apply_click_through(self):
        """设置/清除悬浮窗扩展样式，兼顾可用性与反作弊误报特征。

        - WS_EX_TRANSPARENT：鼠标穿透（仅穿透开启时）
        - WS_EX_LAYERED：穿透或半透明所需
        - WS_EX_NOACTIVATE：穿透时点击不抢前台应用焦点（Discord/OBS 悬浮层同款）
        - WS_EX_TOOLWINDOW：穿透时不进 Alt+Tab / 任务栏，避免被当成前台应用窗口

        WS_EX_LAYERED 不能与 Tk 的 -alpha 互相踩踏：只要开启穿透或 alpha<1.0
        就必须保持 LAYERED，并在每次切换后重新写入 alpha，否则分层窗口会失去
        透明属性（关掉穿透后变全不透明）或在 alpha==1.0 时根本不渲染。

        第 C10 条：hwnd 失效/样式写失败只记日志不抛——从 _build_ui 抛出会启动即
        弹框退出；从热键抛出会打断 toggle 且 click_through 标志与 win32 实态不一致。
        """
        hwnd = getattr(self, "hwnd", None)
        if not hwnd:
            return
        try:
            try:
                alpha = float(getattr(self, "alpha", 1.0))
            except (TypeError, ValueError):
                alpha = 1.0
            alpha = max(0.0, min(1.0, alpha))
            need_layered = bool(self.click_through) or alpha < 1.0
            ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            if self.click_through:
                ex_style |= win32con.WS_EX_TRANSPARENT
                ex_style |= win32con.WS_EX_NOACTIVATE
                ex_style |= win32con.WS_EX_TOOLWINDOW
            else:
                ex_style &= ~win32con.WS_EX_TRANSPARENT
                ex_style &= ~win32con.WS_EX_NOACTIVATE
                ex_style &= ~win32con.WS_EX_TOOLWINDOW
            if need_layered:
                ex_style |= win32con.WS_EX_LAYERED
            else:
                ex_style &= ~win32con.WS_EX_LAYERED
            win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, ex_style)
            if need_layered:
                try:
                    win32gui.SetLayeredWindowAttributes(
                        hwnd, 0, int(round(alpha * 255)), win32con.LWA_ALPHA,
                    )
                except Exception:
                    log.debug("SetLayeredWindowAttributes 失败", exc_info=True)
            win32gui.SetWindowPos(
                hwnd, 0, 0, 0, 0, 0,
                win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
                | win32con.SWP_NOZORDER | win32con.SWP_FRAMECHANGED,
            )
        except Exception:
            log.warning("应用鼠标穿透样式失败（hwnd 可能已失效）", exc_info=True)

    # ---------- 全局热键（Ctrl+Alt+X 穿透 / Ctrl+Alt+←→ 切频道 / Ctrl+Alt+↑↓ 切画面源） ----------

    def start_hotkey(self):
        threading.Thread(
            target=self._hotkey_loop, name="viewer-hotkey", daemon=True
        ).start()

    def _stop_hotkeys(self):
        """退出时唤醒热键线程（GetMessageW 阻塞中），使其走到 UnregisterHotKey。

        第 C8 条：原先 quit() 只置 running=False，热键线程卡在 GetMessageW，
        finally 里的 UnregisterHotKey 基本执行不到；若进程未及时退出会残留占用
        Ctrl+Alt+X / Alt+1..9。用 PostThreadMessageW(WM_QUIT) 打断消息等待。
        """
        tid = getattr(self, "_hotkey_tid", None)
        if tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
            except Exception:
                log.debug("PostThreadMessageW(WM_QUIT) 失败", exc_info=True)
        else:
            # ui-015（2026-09-18）：_hotkey_tid 在线程注册阶段结束才回填，启动期退出
            # 时它为 None。旧实现在这里用 UnregisterHotKey(None, hid) "尽力注销"——
            # 热键是**线程私有**的，主线程调用（hWnd=None）只会注销本线程自己的热键，
            # 是空操作（注释与实现漂移）。真正有效的路径是 quit() 置 running=False 后
            # 注册线程在 finally 里自行注销；这里只留一条日志便于排查。
            log.debug("退出时热键线程尚未回填 tid，注销交由注册线程 finally 完成（已注册 %d 个）",
                      len(getattr(self, "_hotkey_registered", ()) or ()))

    def _notify_hotkey_result(self, registered, failed):
        """主线程：把热键注册结果反映到面板提示与状态栏。

        此前只写 WARNING 日志——Ctrl+Alt+←/→/X 在 Windows 上极易被显卡驱动/
        系统快捷键占用（ERROR_HOTKEY_ALREADY_REGISTERED），用户看不到原因，
        只觉得「快捷键坏了」。
        """
        self._hotkey_registered = set(registered)
        self._hotkey_failed = list(failed)
        self._update_hotkey_hint()
        if not registered:
            msg = "全局热键全部注册失败（被其他程序占用），请用面板按钮操作"
            if failed:
                msg += "：" + "、".join(failed)
            if self.panel is not None:
                try:
                    self._panel_set_status(msg, error=True)
                except Exception:
                    pass
        elif failed:
            if self.panel is not None:
                try:
                    self._panel_set_status(
                        "部分热键被占用失效：" + "、".join(failed), error=True)
                except Exception:
                    pass

    def _update_hotkey_hint(self):
        """按实际注册成功的热键刷新面板副标题，避免提示与现实不符。

        v2.1 现状：Qt 面板把标题/副标题交给 `PanelWindow._room_title` /
        `_main_subtitle`，且**没有暴露"设置副标题文本"的接口**；`_hint_label`
        这个名字在 Tk 版指向 header 里的 ttk.Label，现已不存在。
        因此这里只保留"算出提示文本并落到状态栏"的降级路径：注册结果仍会
        通过 `_notify_hotkey_result` 的 `_panel_set_status` 上屏，用户不会
        完全失去反馈（"热键被占用"这类关键信息仍可见）。
        """
        ok = getattr(self, "_hotkey_registered", set()) or set()
        parts = []
        if HOTKEY_ID_PREV in ok and HOTKEY_ID_NEXT in ok:
            parts.append("Ctrl+Alt+←/→ 换频道")
        if HOTKEY_ID_SRC_PREV in ok and HOTKEY_ID_SRC_NEXT in ok:
            parts.append("Ctrl+Alt+↑/↓ 换画面源")
        if any(HOTKEY_ID_DIRECT_BASE <= h < HOTKEY_ID_DIRECT_BASE + 9 for h in ok):
            parts.append("Alt+1..9 直达")
        if HOTKEY_ID_TOGGLE in ok:
            parts.append("Ctrl+Alt+X 穿透")
        self._hotkey_hint_text = ("   ".join(parts) if parts
                                  else "全局热键均被占用，请用面板操作")

    def _hotkey_loop(self):
        user32 = ctypes.windll.user32
        registered = []
        # B4：注册与配置读取整体纳入 try/finally——原实现中 `cfg["viewer"].get("hotkeys",{})`
        # 的 AttributeError 发生在 try/finally 之前，热键线程直接死亡，刚注册成功的
        # Ctrl+Alt+X / Ctrl+Alt+←→ 永不注销（全局热键泄漏到进程退出）。
        try:
            try:
                self._hotkey_tid = int(threading.get_native_id())
            except Exception:
                self._hotkey_tid = None
            failed = []
            mods = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
            for hid, vk in HOTKEY_DEFS:
                if user32.RegisterHotKey(None, hid, mods, vk):
                    registered.append(hid)
                else:
                    failed.append(HOTKEY_NAMES.get(hid, "热键ID %d" % hid))
            direct_enabled = bool(_viewer_hotkeys_cfg(self.cfg).get("direct", True))
            if direct_enabled:
                for i in range(9):
                    hid = HOTKEY_ID_DIRECT_BASE + i
                    if user32.RegisterHotKey(None, hid, MOD_ALT | MOD_NOREPEAT, VK_1 + i):
                        registered.append(hid)
                    else:
                        failed.append("Alt+%d 直达频道" % (i + 1))
            self._hotkey_registered = set(registered)
            self._hotkey_failed = list(failed)
            if not registered:
                log.warning("全局热键全部注册失败（可能已被其他程序占用）：%s",
                            "、".join(failed) if failed else "未知")
                self._post_ui(lambda: self._notify_hotkey_result([], list(failed)))
                return
            if failed:
                log.warning("部分全局热键注册失败（可能已被其他程序占用）：%s", "、".join(failed))
            else:
                log.info("全局热键注册成功 %d 个", len(registered))
            # 结果上屏：若此刻 mainloop 尚未 ready，回调会被 _post_ui 丢弃——
            # poll 启动后由 _sync_hotkey_notice 补发（见 poll）。
            self._post_ui(lambda: self._notify_hotkey_result(
                list(registered), list(failed)))
            msg = ctypes.wintypes.MSG()
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:  # WM_QUIT 或错误
                    break
                if msg.message != WM_HOTKEY:
                    continue
                if not self.running:
                    break
                try:
                    if msg.wParam == HOTKEY_ID_TOGGLE:
                        self._post_ui(self.toggle_click_through)
                    elif msg.wParam == HOTKEY_ID_PREV:
                        self._post_ui(lambda: self._step_channel(-1))
                    elif msg.wParam == HOTKEY_ID_NEXT:
                        self._post_ui(lambda: self._step_channel(1))
                    elif msg.wParam == HOTKEY_ID_SRC_PREV:
                        self._post_ui(lambda: self._step_source(-1))
                    elif msg.wParam == HOTKEY_ID_SRC_NEXT:
                        self._post_ui(lambda: self._step_source(1))
                    elif HOTKEY_ID_DIRECT_BASE <= msg.wParam < HOTKEY_ID_DIRECT_BASE + 9:
                        self._post_ui(lambda idx=msg.wParam - HOTKEY_ID_DIRECT_BASE:
                                      self.switch_channel(idx))
                except Exception:
                    log.debug("热键回调入队失败", exc_info=True)
        except Exception:
            log.warning("热键线程异常（已注册热键将全部注销）", exc_info=True)
        finally:
            for hid in registered:
                try:
                    user32.UnregisterHotKey(None, hid)
                except Exception:
                    pass
            self._hotkey_registered = set()
            self._hotkey_tid = None
            log.debug("热键已注销 %d 个", len(registered))

    def _step_channel(self, delta):
        """按步长切换频道（-1 上一个 / +1 下一个），到头回绕（与切源一致）。

        旧实现越界 clamp：停在首/末频道时按 ←/→ 看起来「热键失灵」。
        """
        if not self.channels:
            return
        n = len(self.channels)
        cur = self.active_idx if 0 <= self.active_idx < n else 0
        self.switch_channel((cur + delta) % n)

    def _step_source(self, delta):
        """按步长循环切换活动频道的画面源（-1 上一个 / +1 下一个），到头回绕。

        源顺序为 本地画面 → 队友1 → 队友2 → …；无队友共享时不切换，仅提示。
        """
        if not self.channels or not (0 <= self.active_idx < len(self.channels)):
            return
        ch = self.channels[self.active_idx]
        with ch.lock:
            sources = ["local"] + [p.get("id") for p in ch.peers if p.get("id")]
            current = ch.watch_source
        if len(sources) < 2:
            log.debug("频道[%s] 无可切换的队友画面", ch.name)
            if self.panel is not None:
                self._panel_set_status("暂无可切换的队友画面（需队友先共享）")
            return
        try:
            cur_idx = sources.index(current)
        except ValueError:
            cur_idx = 0  # 当前源已失效（队友退出但回落尚未生效）：从本地画面起算
        target = sources[(cur_idx + delta) % len(sources)]
        if not ch.switch_source(target):
            if self.panel is not None:
                self._panel_set_status("切换画面源失败（源不可用或未连接）", error=True)
            return
        desc = self._describe_source(ch, target)
        log.info("频道[%s] 热键切换画面源：%s", ch.name, desc)
        # 不调 _refresh_overlay：切源已清空 last_frame，强制重绘会刷出"连接中…"假状态；
        # 悬浮窗由 poll 在新源首个关键帧到达时重绘，状态行每 15ms 更新即可给出反馈
        if self.panel is not None:
            self._panel_set_status("已观看：%s" % desc)
            try:
                self._panel_refresh_sources()
            except Exception:
                pass


def main():
    # 第 79 条：仅在作为 GUI 应用运行时安装兜底 excepthook（覆盖 load_config /
    # ViewerApp 构造等位于下方 try 之外、异常会逃逸到解释器顶层的启动阶段）。
    # 不在 import 时安装，避免劫持测试套件等仅 import viewer 的进程的全局错误处理。
    # 第 100 条 + 第 136 条（C3）：主线程/工作线程两份兜底合并进 ui_common，
    # get_root 保留"以 Tk 根窗口为父弹窗"的原语义。
    ui_common.install_excepthooks(APP_NAME, get_root=lambda: _TK_ROOT)
    parser = argparse.ArgumentParser(description="画面观看端（TCP 客户端 + 置顶悬浮窗）")
    parser.add_argument(
        "--addr", help="服务端地址 host:port，本次运行作为首个频道使用（无频道时覆盖 viewer.server_addr）"
    )
    args = parser.parse_args()

    cfg = load_config()
    logger.setup_logger(cfg)
    addr_override = None
    if args.addr:
        # 第 100 条：server_addr 仅在频道列表为空时被读取，已有频道时旧实现把参数
        # 静默忽略（却写盘并打印"已使用"）。改为：始终作为临时频道生效；只有确实
        # 没有频道时才写回 server_addr（保持向后兼容的持久化语义）。
        addr_override = args.addr
        if not (cfg["viewer"].get("channels") or []):
            cfg["viewer"]["server_addr"] = args.addr
            # cfg-013：main 阶段尚无面板/状态栏，保存失败只记日志
            if not save_config(cfg, "viewer"):
                log.warning("--addr 写回配置失败（另一实例持锁？），本次运行仍按该地址连接")
        log.info("已使用命令行地址 %s（作为首个频道，不写入配置）", args.addr)

    enable_dpi_awareness()

    # A3（第 133 条）的 v2.1 版：双击到 splash 可见的间隔仍要尽量短，但**不能再建
    # Tk 窗口**。旧实现先 `tk.Tk()` 上屏一个 Tk splash，再在 `run()` 里进入 Qt 主循环
    # ——两套消息循环抢同一个线程，那个 Tk 顶层窗（无边框 + 置顶 + 不在任务栏）在
    # Qt 事件循环里收不到 destroy，会一直盖在屏幕正中，只能杀进程关掉（ui-038 的
    # 那种幽灵窗）。现在改为：先只建 QApplication（不建窗口），splash 由 ui.splash
    # 创建；`_load_heavy()` 之后由 `run()` 关掉它。
    #
    # DPI 的顺序仍然是"声明在前、建窗口在后"：`enable_dpi_awareness()` 必须在创建
    # 第一个 HWND 之前——Windows 在进程创建第一个窗口时把 DPI 感知定死，之后
    # 服务端直接返回 E_ACCESSDENIED（第 36 条 / ui-020）。
    splash_win = None
    try:
        import ui.dpi as ui_dpi
        import ui.splash as ui_splash
        from ui.viewer.app import ensure_app as _ensure_qt_app

        # ui.dpi 的判据是"声明后复查上下文"，不看 enable_dpi_awareness 的返回值
        # （它在进程已是 PER_MONITOR 时同样返回 True，见 ui/dpi.py 的实测记录）。
        ui_dpi.hand_over_to_qt(warn_log=log.warning)
        _ensure_qt_app(["cooppeek-viewer"])
        splash_win = ui_splash.create_splash()
    except Exception:
        # splash 失败时静默降级（第 133 条的老约定），Qt 界面照常启动
        log.debug("Qt splash 创建失败，降级为常规启动", exc_info=True)
        splash_win = None
    try:
        _load_heavy()
        app = ViewerApp(cfg, addr_override=addr_override)
        app.run(splash_win=splash_win)
    except Exception:
        log.exception("程序异常退出")
        # ui-038：splash 之后任一步抛错（_load_heavy 缺 cv2/PIL、ViewerApp 构造失败）
        # 都必须收掉那个无边框+置顶+无任务栏按钮的"正在启动…"窗——否则它盖在屏幕
        # 正中，连模态报错框都被压在它下面，用户只能杀进程，且恰在最需要看清错误时。
        if splash_win is not None:
            try:
                splash_win.close()
                splash_win.deleteLater()
            except Exception:
                pass
        try:
            messagebox.showerror(
                APP_NAME, "程序遇到错误，已写入 logs 目录日志文件"
            )
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
