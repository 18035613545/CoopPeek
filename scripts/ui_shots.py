# -*- coding: utf-8 -*-
"""CoopPeek v3.0 UI 离屏截图脚本：用真实字体 + WA_DontShowOnScreen 渲染全部主界面。"""

from __future__ import annotations

import argparse
import os
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _synthetic_game_frame(w: int = 854, h: int = 480) -> np.ndarray:
    """生成带渐层网格与战术小地图色块的合成 BGR 帧（顺带验证 854 非 4 字节对齐宽度）。"""
    yy, xx = np.mgrid[0:h, 0:w]
    b = np.clip((40 + (xx * 70) // max(1, w) + (yy * 30) // max(1, h)), 0, 255).astype(np.uint8)
    g = np.clip((28 + ((w - xx) * 55) // max(1, w) + (yy * 40) // max(1, h)), 0, 255).astype(
        np.uint8
    )
    r = np.clip((26 + (yy * 60) // max(1, h)), 0, 255).astype(np.uint8)
    img = np.stack([b, g, r], axis=2)
    # 战术十字准星与模拟小地图块，视觉上更接近真实游戏画面
    cy, cx = h // 2, w // 2
    img[cy - 1 : cy + 2, cx - 18 : cx + 19] = (235, 245, 250)
    img[cy - 18 : cy + 19, cx - 1 : cx + 2] = (235, 245, 250)
    img[24:134, 24:154] = (46, 38, 32)
    img[24:26, 24:154] = (140, 120, 95)
    img[132:134, 24:154] = (140, 120, 95)
    img[24:134, 24:26] = (140, 120, 95)
    img[24:134, 152:154] = (140, 120, 95)
    img[68:78, 80:90] = (122, 168, 77)  # 队友绿点
    img[90:98, 108:116] = (106, 106, 217)  # 目标红点
    return img


def _save(widget: object, path: str, dpr: int = 2) -> bool:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QWidget

    assert isinstance(widget, QWidget)
    app = QApplication.instance()
    assert app is not None
    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    widget.show()
    app.processEvents()
    img = widget.grab().toImage()
    if dpr != 1:
        img = img.scaled(
            img.width() * dpr,
            img.height() * dpr,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    ok = bool(img.save(path, "PNG"))
    allow_close = getattr(widget, "allow_close", None)
    if callable(allow_close):
        allow_close()
    widget.close()
    return ok


def _fake_snapshots() -> list[object]:
    from cooppeek.viewer.channel import ChannelSnapshot

    return [
        ChannelSnapshot(
            name="周末开黑",
            addr="frp.example.com:20001",
            status="receiving",
            auth_msg="",
            fps=60.0,
            latency_ms=16.0,
            latency_p50=15.0,
            latency_p95=24.0,
            video_mode=True,
            codec_name="H.264",
            watch_source="peer:2",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="周末开黑小队",
        ),
        ChannelSnapshot(
            name="备用线路",
            addr="10.0.0.5:5700",
            status="connecting",
            auth_msg="",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=False,
            codec_name="—",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="备用房",
        ),
        ChannelSnapshot(
            name="本机回环",
            addr="127.0.0.1:5700",
            status="disconnected",
            auth_msg="",
            fps=0.0,
            latency_ms=0.0,
            latency_p50=0.0,
            latency_p95=0.0,
            video_mode=False,
            codec_name="—",
            watch_source="local",
            sharing=False,
            backlog_ms=0.0,
            drop_pct=0.0,
            room_name="",
        ),
    ]


def _fake_members() -> list[object]:
    from cooppeek.protocol.messages import RoomMember

    return [
        RoomMember(
            id="peer:2", name="小明", addr="10.0.0.7", sharing=True, watching="local", stale=False
        ),
        RoomMember(
            id="peer:3", name="小红", addr="10.0.0.9", sharing=True, watching="peer:2", stale=False
        ),
        RoomMember(
            id="viewer:4",
            name="阿杰",
            addr="10.0.0.12",
            sharing=False,
            watching="peer:2",
            stale=False,
        ),
        RoomMember(
            id="viewer:5",
            name="我",
            addr="10.0.0.15",
            sharing=False,
            watching="peer:2",
            stale=False,
            is_self=True,
        ),
    ]


def shot_viewer_panel(out_dir: str) -> bool:
    from cooppeek.ui.viewer_app import ensure_qt_app
    from cooppeek.ui.viewer_panel import ViewerPanelWindow

    ensure_qt_app(["ui_shots"])
    p = ViewerPanelWindow()
    snaps = _fake_snapshots()
    p.set_channels(snaps, 0)  # type: ignore[arg-type]
    p.set_room("周末开黑小队", _fake_members(), "peer:2")  # type: ignore[arg-type]
    p.set_preview_frame(_synthetic_game_frame())
    p.set_width_value(480)
    p.set_alpha_value(0.90)
    p.set_status("已就绪 · 6 组全局热键生效")
    p.resize(960, 620)
    return _save(p, os.path.join(out_dir, "viewer-panel.png"))


def shot_viewer_empty(out_dir: str) -> bool:
    from cooppeek.ui.viewer_app import ensure_qt_app
    from cooppeek.ui.viewer_panel import ViewerPanelWindow

    ensure_qt_app(["ui_shots"])
    p = ViewerPanelWindow()
    p.set_channels([], 0)
    p.set_status("点击左侧 + 或中间按钮粘贴 CP3 邀请码加入")
    p.resize(920, 580)
    return _save(p, os.path.join(out_dir, "viewer-empty.png"))


def shot_viewer_overlay(out_dir: str) -> bool:
    from cooppeek.ui.overlay import OverlayWindow
    from cooppeek.ui.viewer_app import ensure_qt_app

    ensure_qt_app(["ui_shots"])
    w = OverlayWindow(
        "等待连接…",
        on_toggle_panel=lambda: None,
        on_next_source=lambda: None,
        on_toggle_click_through=lambda: None,
    )
    w.set_display_width(480)
    w.show_frame(_synthetic_game_frame())
    w.update_status("周末开黑 · 小明 · 60fps · 16ms P95:24", "H.264")
    return _save(w, os.path.join(out_dir, "viewer-overlay.png"))


def shot_host_console(out_dir: str) -> bool:
    from cooppeek.ui.host_console import HostConsoleWindow
    from cooppeek.ui.viewer_app import ensure_qt_app

    ensure_qt_app(["ui_shots"])
    c = HostConsoleWindow(
        runtime=None, monitors=["0: 全部屏幕 (2560x1440)", "1: 主显示器 (2560x1440)"]
    )
    c.set_server_status("运行中 · 127.0.0.1:5700", "ok")
    c.set_perf_text("60fps · 1.2 MB/s · h264_nvenc", "online")
    c.set_net_status("外网连通正常", "ok")
    c.set_frp_status(True)
    c.set_room_fields("周末开黑小队", "frp.example.com:20001")
    c.set_clients(
        [
            (
                "小明",
                "10.0.0.7",
                "12m",
                "1.2 MB/s",
                "860 MB",
                "正常",
                True,
                "online",
                "服务端丢帧：0",
                "peer:1",
                True,
                "local",
            ),
            (
                "小红",
                "10.0.0.9",
                "8m",
                "820 KB/s",
                "410 MB",
                "正常",
                True,
                "online",
                "服务端丢帧：0",
                "viewer:2",
                False,
                "peer:1",
            ),
            (
                "阿杰",
                "10.0.0.12",
                "3m",
                "410 KB/s",
                "72 MB",
                "丢帧 2",
                False,
                "busy",
                "服务端丢帧：2",
                "viewer:3",
                False,
                "local",
            ),
        ]
    )
    for line in (
        "21:01:02 INFO  共享端已启动，监听 127.0.0.1:5700",
        "21:01:03 INFO  SakuraFrp 隧道就绪：frp.example.com:20001",
        "21:01:09 INFO  客户端接入: 小明（PBKDF2 挑战应答通过）",
        "21:01:12 INFO  客户端接入: 小红（当前 2 个客户端）",
        "21:01:21 INFO  编码器 h264_nvenc 已就绪（1920x1080，2000 Kbps）",
        "21:02:05 WARN  观众 阿杰 反馈积压 240ms，ABR 降档微调码率",
    ):
        c.append_log(line)
    c.set_status("已复制 CP3 邀请码（目标 frp.example.com:20001）")
    c.resize(960, 680)
    return _save(c, os.path.join(out_dir, "host-console.png"))


def shot_quick_join(out_dir: str) -> bool:
    from cooppeek.protocol.invite import make_invite
    from cooppeek.ui.dialogs import QuickJoinDialog
    from cooppeek.ui.viewer_app import ensure_qt_app

    ensure_qt_app(["ui_shots"])
    d = QuickJoinDialog()
    d._input.setText(make_invite("frp.example.com:20001", room_name="周末开黑小队"))
    d.adjustSize()
    return _save(d, os.path.join(out_dir, "quick-join-wizard.png"))


def shot_cred_dialog(out_dir: str) -> bool:
    from cooppeek.ui.dialogs import LoginDialog
    from cooppeek.ui.viewer_app import ensure_qt_app

    ensure_qt_app(["ui_shots"])
    d = LoginDialog(
        "周末开黑小队",
        "frp.example.com:20001",
        initial_user="hero",
        error_text="用户名或密码错误（用户名区分大小写）",
    )
    d.adjustSize()
    return _save(d, os.path.join(out_dir, "cred-dialog.png"))


def shot_about_dialog(out_dir: str) -> bool:
    from cooppeek.core.constants import APP_VERSION
    from cooppeek.core.update import FAQ_URL, RELEASES_URL
    from cooppeek.ui.dialogs import AboutDialog
    from cooppeek.ui.viewer_app import ensure_qt_app

    ensure_qt_app(["ui_shots"])
    d = AboutDialog(
        version=APP_VERSION,
        links=[("GitHub 发布页", RELEASES_URL), ("常见问题 (FAQ)", FAQ_URL)],
        auto_update_enabled=False,
        on_check_update=lambda _cb: False,
    )
    d.adjustSize()
    return _save(d, os.path.join(out_dir, "about-dialog.png"))


SHOTS = {
    "panel": shot_viewer_panel,
    "empty": shot_viewer_empty,
    "overlay": shot_viewer_overlay,
    "host": shot_host_console,
    "join": shot_quick_join,
    "cred": shot_cred_dialog,
    "about": shot_about_dialog,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="渲染 CoopPeek v3.0 界面截图")
    parser.add_argument("--out", default=os.path.join(ROOT, "docs", "ui-preview", "rendered"))
    parser.add_argument("--only", choices=sorted(SHOTS.keys()), help="只渲染指定截图")
    args = parser.parse_args(argv)
    os.makedirs(args.out, exist_ok=True)
    targets = [args.only] if args.only else list(SHOTS.keys())
    all_ok = True
    for key in targets:
        ok = SHOTS[key](args.out)
        print("[%s] %s" % ("OK" if ok else "FAIL", key))
        all_ok = all_ok and ok
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
