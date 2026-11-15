# -*- coding: utf-8 -*-
"""DPI 感知交接：从"手动声明"换成"Qt 优先、必要时补声明"。

历史与根因（这段是理解为什么不能直接删掉调用的关键）
------------------------------------------------------
- 第 36 条 / ui-020（2026-09-18）：`enable_dpi_awareness()` 必须早于任何窗口——
  Windows 在进程创建**第一个 HWND** 时把 DPI 感知定死，此后再声明服务端直接
  返回 `E_ACCESSDENIED`。
- 第 133 条：为了把 splash 提前，`tk.Tk()` 被提到声明之前，于是声明必然失败且
  返回值被丢弃（完全静默）。这正是"复发点"。
- capture-005（2026-09-20）：`--console` 模式也**必须**声明。不声明时 mss
  （`EnumDisplayMonitors` → 逻辑像素）与 dxcam（物理像素）两套坐标口径不同，
  系统缩放≠100% 时区域/副屏采集截错位置。且 `vendor/dxcam` 会在模块级自己调
  `SetProcessDpiAwareness(2)`——同一进程前后两套口径。

Qt 接管后的真实情况（本机实测，不是推演）
-----------------------------------------
1. Qt 的 Windows 平台插件在初始化时**会自己**声明
   `DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2(-4)`；若进程已是 PMv2 则跳过。
2. 因此"手动先声明 PMv2 + Qt 再声明 PMv2"**并不冲突**：先设的赢，Qt 检测到
   已是 V2 就不重复设置，不会出现 `SetProcessDpiAwarenessContext() failed`。
3. 真正会出 `拒绝访问` 的情形是：**进程已被抬到别的等级**（例如本机这个 pwsh
   宿主把子进程锁成 `PER_MONITOR` 非 V2），此时 Qt 想升级到 V2 就会失败，
   而手动调用的返回值同样是 0。也就是说——**谁先谁后都救不回来**，那是宿主
   环境决定的。把这种失败当成"代码顺序错了"去调，只是在追一个假问题。

结论：顺序仍然保留（先声明，再建窗口/再交给 Qt），因为它对"初始为 UNAWARE
的干净进程"有实际收益——能省掉 Qt 自己那一次声明，且 `--console` 分支没有 Qt，
只能靠手动声明。但不把 Qt 之后的失败当错误报，只降级为 debug。

线程约束：`SetProcessDpiAwareness*` 必须在创建任何窗口之前、主线程上调用。
"""
import logging
import sys

log = logging.getLogger(__name__)

#: 进程 DPI 感知等级（与 `common.enable_dpi_awareness` 的取值一致）
_CTX_PER_MONITOR_V2 = -4


def process_dpi_awareness():
    """读取**进程级** DPI 感知上下文名；非 Windows / 读取失败返回 None。

    注意用 `GetProcessDpiAwareness` 而不是 `GetThreadDpiAwarenessContext`：
    后者反映"当前线程"，Qt 在个别代码路径会临时用
    `SetThreadDpiAwarenessContext` 改写线程值，据此判断进程状态会得出错的结论。
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        value = ctypes.c_int()
        hr = ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(value))
        if hr != 0:
            return None
        # 必须取 `.value`：ctypes.c_int 实例**不可哈希**，直接拿去 dict.get 会抛
        # TypeError 并被下面的 except 吞掉，表现为"永远返回 None"——一个不会
        # 报错、只会让日志里等级恒为"未知"的静默缺陷（本次实测踩到）。
        return {0: "UNAWARE", 1: "SYSTEM_AWARE",
                2: "PER_MONITOR"}.get(int(value.value), str(value.value))
    except Exception:
        log.debug("读取进程 DPI 感知等级失败", exc_info=True)
        return None


def declared_per_monitor_v2():
    """当前调用上下文是否已是 PerMonitorV2。用于"已经足够好，不必再声明"的短路。

    `GetProcessDpiAwareness` 只区分到 PER_MONITOR(2)，**看不出 V2 与 V1 的差别**，
    而本项目要的正是 V2（V1 在跨屏拖动时不会自动重排）。因此这里问上下文相等性。

    用的是线程上下文而不是进程上下文：`SetProcessDpiAwarenessContext` 会同时设定
    进程默认值，主线程在启动阶段（尚无窗口）两者一致，足够作为判据。若拿不到
    （非 Windows / API 缺失）按 False 处理——宁可多声明一次，多声明是幂等的。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        u = ctypes.windll.user32
        ctx = u.GetThreadDpiAwarenessContext()
        return bool(u.AreDpiAwarenessContextsEqual(
            ctx, ctypes.c_void_p(_CTX_PER_MONITOR_V2)))
    except Exception:
        log.debug("读取 DPI 上下文失败", exc_info=True)
        return False


def hand_over_to_qt(warn_log=None):
    """在**创建 QApplication 之前**调用：尽量把进程抬到 PerMonitorV2。

    与旧实现（`common.enable_dpi_awareness()`）的差别只有两点，都不改语义：
    1. 已是 PMv2 时短路，不做无意义的重复声明；
    2. 失败不再当成"必须在窗口前修好"的硬问题——它会由 Qt 再尝试一次，
       真失败通常意味着宿主环境锁定了等级，改调用顺序也救不回来。
       所以默认只记 debug；需要用户可见时传 `warn_log`。

    返回 True 表示"进程现在确实是 PMv2"。**注意**：`common.enable_dpi_awareness()`
    返回 True 并不等于升到了 V2——它的第二级回退 `SetProcessDpiAwareness(2)` 在
    进程已经是 PER_MONITOR 时同样返回 S_OK（幂等成功）。所以必须**声明后复查
    实际上下文**，不能拿它的返回值当结论（本次实测踩到：进程实际是
    PER_MONITOR，函数却报 True）。
    """
    if declared_per_monitor_v2():
        return True
    try:
        import common
    except Exception:
        log.debug("common 不可用，跳过 DPI 交接", exc_info=True)
        return False
    try:
        declared = bool(common.enable_dpi_awareness())
    except Exception:
        log.debug("DPI 声明抛异常", exc_info=True)
        declared = False
    # 真正的判据是上下文等级，不是 API 返回值
    if declared and declared_per_monitor_v2():
        return True
    # 失败：给出可执行的解释，而不是一句"失败"
    level = process_dpi_awareness() or "未知"
    msg = ("DPI 感知未能抬到 PerMonitorV2（当前进程级=%s）。若系统缩放≠100%%，"
           "界面文字可能发虚、命令行模式的采集坐标可能与 dxcam 物理像素口径"
           "不一致。通常由宿主程序预先锁定 DPI 等级导致，重启本程序通常即可恢复。" % level)
    if warn_log is not None:
        try:
            warn_log(msg)
        except Exception:
            pass
    else:
        log.debug("%s", msg)
    return False
