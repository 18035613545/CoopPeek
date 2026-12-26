# -*- coding: utf-8 -*-
"""联机一眼 CoopPeek 观看端入口（v3.0 极薄启动器，核心逻辑在 cooppeek.viewer / cooppeek.ui）。"""

from __future__ import annotations

import argparse
import sys

from cooppeek.core.config import cfg_section, load_config, save_config
from cooppeek.core.constants import APP_NAME
from cooppeek.core.logging import get_logger, install_excepthooks, setup_logger
from cooppeek.ui.bootstrap import notify_gui_crash, splash_session
from cooppeek.ui.dpi import hand_over_to_qt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="%s 观看端（低延迟解码 + 置顶悬浮窗）" % APP_NAME)
    parser.add_argument("--addr", help="临时连接的共享端地址 host:port（无已保存频道时写入配置）")
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="非阻塞启动自检（校验 Qt/OpenCV/PyAV 与主界面构造后立即退出）",
    )
    args = parser.parse_args(argv)

    cfg = load_config()
    setup_logger(cfg)
    log = get_logger()
    # 自检模式下禁用崩溃弹窗，避免 CI 无人值守运行时卡在模态 QMessageBox
    install_excepthooks(APP_NAME, on_error=None if args.smoke_test else notify_gui_crash)

    addr_override: str | None = None
    if args.addr:
        addr_override = args.addr.strip()
        viewer_cfg = cfg_section(cfg, "viewer")
        if not (viewer_cfg.get("channels") or []):
            viewer_cfg["server_addr"] = addr_override
            cfg["viewer"] = viewer_cfg
            if not save_config(cfg, "viewer"):
                log.warning("--addr 写回配置失败，本次运行仍按该地址连接")
        log.info("已使用命令行地址 %s", addr_override)

    # 先提升 DPI 感知，再建 QApplication 与启动画面
    hand_over_to_qt(warn_log=log.warning)

    with splash_session(["cooppeek-viewer"], "正在加载观看端界面…") as splash:
        from cooppeek.ui.viewer_app import ViewerApp, ensure_qt_app

        if args.smoke_test:
            from cooppeek.media import codec

            if not codec._AV_AVAILABLE:
                raise RuntimeError("PyAV 不可用，观看端视频解码依赖缺失")
            qt_app = ensure_qt_app(["cooppeek-viewer"])
            app = ViewerApp(
                cfg,
                addr_override=addr_override,
                auto_start_channels=False,
                enable_hotkeys=False,
            )
            try:
                qt_app.processEvents()
            finally:
                app.shutdown()
            if splash is not None:
                splash.finish()
            log.info("观看端启动自检通过")
            return 0

        app = ViewerApp(cfg, addr_override=addr_override)
        if splash is not None:
            splash.set_status("正在准备主界面…")
        return app.run(splash=splash)


if __name__ == "__main__":
    sys.exit(main())
