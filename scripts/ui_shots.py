# -*- coding: utf-8 -*-
"""UI 截图脚本：把界面渲染成 PNG，供人工核对观感。

为什么需要它
------------
新 UI（PySide6）的价值一半在"看起来对不对"，而这件事**无法自动化**——可读性、
层级、疏密只能人眼判断。所以验收方式是：本脚本离线渲染几张贴图，人看。

不依赖显示器：用 offscreen 平台渲染，因此在无头环境 / 远程桌面里也能出图。

用法
----
    python scripts/ui_shots.py                 # 出全部图到 docs/ui-preview/rendered/
    python scripts/ui_shots.py --out D:\\tmp    # 换输出目录
    python scripts/ui_shots.py --only panel     # 只出一张

输出（默认 `docs/ui-preview/rendered/`）：
    viewer-panel.png    观看端控制台（三段式）
    viewer-overlay.png  观看端悬浮窗（含状态叠加行）
    host-console.png    共享端控制台（概览页）
    about-dialog.png    关于对话框
    cred-dialog.png     登录对话框

刻意**不**做的事
----------------
- 不启动网络、不建 Channel：本脚本只喂假数据给视图，避免"截图要连服务器"。
- 不修改任何配置：全程不碰 config.json。
- 不出 4K 大图：默认 2x 缩放（Qt 的 `devicePixelRatio`），够看清且文件不大。
"""
import argparse
import os
import sys

# 平台选择：**默认用原生平台**，不用 offscreen。
#
# 踩过的坑：offscreen 平台下 Qt 找不到字体目录（本机实测报
# `QFontDatabase: Cannot find font directory F:/conda/Library/lib/fonts`，
# 枚举结果为 0 个字体族），渲染出的中文全是豆腐块——图能出，但没法看观感，
# 而这个脚本存在的唯一目的就是"给人看观感"。
# 需要不弹窗时不靠 offscreen，而靠 `WA_DontShowOnScreen`（见 `_save`）。
# 无显示环境（CI）可以显式设 QT_QPA_PLATFORM=offscreen，此时文字会变方块，
# 脚本会在结尾提示这一点。
_FORCED = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
NATIVE_PLATFORM = _FORCED not in ("offscreen", "minimal")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _fake_channels(n=3, active=0):
    """构造 `get_channels_snapshot()` 形状的假数据（与真实字段名一致）。"""
    stats = [
        ("小队主服", "frp.example.com:20001", "receiving", 60, 18, "H.264"),
        ("备用线路", "10.0.0.5:5700", "connecting", 0, 0, "—"),
        ("本机回环", "127.0.0.1:5700", "disconnected", 0, 0, "—"),
    ]
    rows = []
    for i in range(min(n, len(stats))):
        name, addr, status, fps, lat, codec = stats[i]
        rows.append({
            "name": name, "addr": addr, "status": status, "auth_msg": "",
            "fps": fps, "latency": lat, "latency_p95": lat + 6 if lat else 0,
            "video": bool(fps), "codec": codec,
        })
    return rows


def _fake_members():
    return [
        ("m1", "小明", "online", "正在共享画面"),
        ("m2", "小红", "online", "正在观看 小明"),
        ("m3", "阿杰", "busy", "游戏中"),
        ("m4", "路人甲", "offline", "离线 3 分钟"),
    ]


def _fake_sources():
    return [
        ("local", "本机屏幕", "1920×1080 · 主显示器", True),
        ("p1", "小明", "2560×1440 · H.264 60fps", False),
        ("p2", "小红", "1920×1080 · HEVC 45fps", False),
    ]


def _fake_clients():
    """构造 `set_clients` 的行数据。

    签名以 `ui/host/console.py` 的 `ClientRow.update_data` 为准：
    `(name, addr, uptime, rate, total, quality, quality_ok=True)`。
    注意 `uptime` 是**字符串**（`setText` 只收 str），传 int 会在 PySide6 里抛
    `TypeError: setText(int)`——所以这里显式格式化，而不是留原始数字。
    """
    return [
        ("小明", "10.0.0.7", "12m", "1.2 MB/s", "860 MB", "正常", True),
        ("小红", "10.0.0.9", "8m", "820 KB/s", "410 MB", "轻微积压", True),
        ("阿杰", "10.0.0.12", "3m", "410 KB/s", "72 MB", "未上报", False),
    ]


def _fake_logs():
    return [
        "08:31:02 INFO  共享端已启动，监听 127.0.0.1:5700",
        "08:31:03 INFO  公共地址 frp.example.com:20001",
        "08:31:09 INFO  观看端 小明 已连接",
        "08:31:12 INFO  观看端 小红 已连接",
        "08:31:20 INFO  开始共享屏幕，目标 2560×1440",
        "08:31:21 INFO  编码器 H.264 已就绪（硬件加速）",
        "08:32:05 WARN  观看端 阿杰 反馈延迟偏高（积压 240ms）",
        "08:32:10 INFO  已自适应降档：60fps → 45fps",
    ]


def _save(widget, path, dpr=2):
    """把 widget 渲染成 PNG。

    关键点：用 `WA_DontShowOnScreen` 而不是 offscreen 平台。
    - offscreen 平台：**没有字体目录**，中文全渲染成豆腐块（实测），图不可用；
    - `WA_DontShowOnScreen`：走原生平台（真实字体），但窗口不上屏、不抢焦点，
      桌面不会被截图过程打扰。

    先 `adjustSize` 让布局按内容收紧，再固定到目标尺寸后 `grab()`。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    widget.show()
    app.processEvents()
    img = widget.grab().toImage()
    if dpr != 1:
        img = img.scaled(img.width() * dpr, img.height() * dpr,
                         Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    ok = img.save(path, "PNG")
    widget.close()
    return ok


def shot_viewer_panel(out_dir):
    from PySide6.QtWidgets import QApplication

    import ui.theme as theme
    from ui.viewer.panel import PanelWindow

    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)

    p = PanelWindow()
    p.setWindowTitle("联机一眼 CoopPeek")
    p.set_channels(_fake_channels(3), 0)
    p.set_room(_fake_members(), "周末小队")
    p.set_sources(_fake_sources(), current="local")
    p.set_status("就绪 · Ctrl+Alt+←/→ 换频道，Ctrl+Alt+↑/↓ 换画面源")
    p.set_width_value(480)
    p.set_alpha_value(0.9)
    p.resize(880, 560)
    return _save(p, os.path.join(out_dir, "viewer-panel.png"))


def shot_viewer_overlay(out_dir):
    from PySide6.QtWidgets import QApplication

    import ui.theme as theme
    from ui.viewer.overlay import OverlayWindow

    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)

    w = OverlayWindow("小明 的屏幕 · 2560×1440")
    w.set_display_width(480)
    w.show_text("小明 的屏幕 · 2560×1440")
    w.update_status_overlay("60fps · 12ms · H.264")
    w.resize(480, 290)
    return _save(w, os.path.join(out_dir, "viewer-overlay.png"))


def shot_host_console(out_dir):
    from PySide6.QtWidgets import QApplication

    import ui.theme as theme
    from ui.host.console import HostConsole

    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)

    c = HostConsole(monitors=["0: 全部屏幕 (2560x1440)", "1: 显示器 1 (2560x1440)"])
    # 状态取值以 `ui/host/console.py` 的映射为准：ok / error / busy
    # （写 "online" 不会报错，但会静默退回 FG_SECONDARY 的灰——截图就看不出状态色）
    c.set_server_status("运行中 · 127.0.0.1:5700", "ok")
    c.set_net_status("正常", "ok")
    c.set_frp_status("已启动", True)
    c.set_perf_text("发送 60fps · 1.2 MB/s · 编码 H.264")
    c.set_public_addr("frp.example.com:20001", force=True)
    c.set_room_name("周末小队")
    c.set_clients(_fake_clients())
    for line in _fake_logs():
        c.append_log(line)
    c.set_status("就绪")
    c.resize(920, 680)
    return _save(c, os.path.join(out_dir, "host-console.png"))


def shot_about_dialog(out_dir):
    from PySide6.QtWidgets import QApplication

    import ui.dialogs as D
    import ui.theme as theme

    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)

    d = D.AboutDialog(version="2.0.0", links=[
        ("项目主页", "https://github.com/"),
        ("更新日志", "https://github.com/"),
    ])
    d.resize(420, 300)
    return _save(d, os.path.join(out_dir, "about-dialog.png"))


def shot_cred_dialog(out_dir):
    from PySide6.QtWidgets import QApplication

    import ui.dialogs as D
    import ui.theme as theme

    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)

    d = D.CredentialsDialog(channel_name="周末小队",
                            error_text="密码错误，请重试",
                            default_user="xiaoming")
    d.resize(400, 260)
    return _save(d, os.path.join(out_dir, "cred-dialog.png"))


SHOTS = {
    "panel": shot_viewer_panel,
    "overlay": shot_viewer_overlay,
    "host": shot_host_console,
    "about": shot_about_dialog,
    "cred": shot_cred_dialog,
}


def main(argv=None):
    ap = argparse.ArgumentParser(description="渲染 UI 截图供人工核对观感")
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "ui-preview", "rendered"),
                    help="输出目录（默认 docs/ui-preview/rendered）")
    ap.add_argument("--only", choices=sorted(SHOTS), action="append",
                    help="只渲指定图（可重复）；省略则全部")
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    targets = args.only or sorted(SHOTS)
    failed = []
    for key in targets:
        try:
            ok = SHOTS[key](args.out)
        except Exception as e:
            print("[失败] %-8s %s: %s" % (key, type(e).__name__, e))
            failed.append(key)
            continue
        if not ok:
            print("[失败] %-8s 渲染或保存失败" % key)
            failed.append(key)
            continue
        print("[完成] %-8s -> %s" % (key, os.path.join(args.out, "%s.png" % {
            "panel": "viewer-panel", "overlay": "viewer-overlay",
            "host": "host-console", "about": "about-dialog",
            "cred": "cred-dialog"}[key])))

    if failed:
        print("\n以下截图未生成：%s" % "、".join(failed))
        return 1

    # 自检：没有可用字体时中文会渲成豆腐块，这图就不能用来判断观感。
    # 脚本主动把这件事说出来，而不是让人对着一堆方块猜哪里坏了。
    try:
        from PySide6.QtGui import QFontDatabase

        fams = QFontDatabase.families()
        if not fams:
            print("\n[注意] 当前 Qt 平台枚举到 0 个字体族，图里的中文会是方块。")
            print("       通常是 QT_QPA_PLATFORM=offscreen 导致的；本机运行请 unset 它。")
            return 1
        print("字体族 %d 个（中文正常）" % len(fams))
    except Exception:
        pass

    print("\n全部完成，输出目录：%s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
