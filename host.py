# -*- coding: utf-8 -*-
"""联机一眼 CoopPeek 共享端入口（v3.0 极薄启动器，核心逻辑在 cooppeek.host / cooppeek.ui）。"""

from __future__ import annotations

import argparse
import sys
import threading
import time

from cooppeek.core.config import cfg_section, load_config, save_config
from cooppeek.core.constants import APP_NAME
from cooppeek.core.logging import get_logger, install_excepthooks, setup_logger
from cooppeek.host.runtime import HostRuntime
from cooppeek.ui.dpi import hand_over_to_qt


def _notify_gui_crash(title: str, body: str) -> None:
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        if QApplication.instance() is not None:
            QMessageBox.critical(None, title, body)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="%s 共享端（屏幕采集 + H.264/HEVC 编码 + TCP 服务）" % APP_NAME
    )
    parser.add_argument("--port", type=int, help="可选：覆盖监听端口并写回 config.json")
    parser.add_argument("--console", action="store_true", help="无界面命令行模式")
    args = parser.parse_args(argv)

    cfg = load_config()
    setup_logger(cfg)
    log = get_logger()
    install_excepthooks(APP_NAME, on_error=_notify_gui_crash if not args.console else None)

    if args.port is not None:
        host_cfg = cfg_section(cfg, "host")
        host_cfg["port"] = args.port
        cfg["host"] = host_cfg
        if save_config(cfg, "host"):
            log.info("监听端口已覆盖为 %d 并写入 config.json", args.port)
        else:
            log.warning("监听端口未能写盘，本次运行按 %d 监听", args.port)

    # DPI 声明必须在创建任何窗口或采集会话前完成（--console 同样需要统一 mss/dxcam 坐标）
    hand_over_to_qt(warn_log=log.warning)

    splash = None
    if not args.console:
        try:
            from cooppeek.ui.splash import SplashWindow
            from cooppeek.ui.viewer_app import ensure_qt_app

            ensure_qt_app(["cooppeek-host"])
            splash = SplashWindow("正在启动共享端服务…")
            splash.show()
            splash.set_status("正在启动共享端服务…")
        except Exception:
            log.debug("启动画面初始化失败，跳过", exc_info=True)
            splash = None

    try:
        runtime = HostRuntime(cfg)
        if cfg_section(cfg_section(cfg, "host"), "frp").get("auto_start"):
            if splash is not None:
                splash.set_status("正在启动内网穿透隧道…")
            ok, msg = runtime.frp.start()
            (log.info if ok else log.warning)("%s", msg)
        if splash is not None:
            splash.set_status("正在启动共享监听服务…")
        runtime.start_server()

        if args.console:
            log.info("已进入命令行模式，按 Ctrl+C 退出")
            try:
                while not runtime.stop_event.is_set():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                log.info("收到中断信号，正在关闭共享端…")
            finally:
                runtime.shutdown()
            return 0

        from cooppeek.ui.host_console import run_host_gui

        return run_host_gui(runtime, splash=splash)
    except BaseException:
        if splash is not None:
            splash.finish()
        raise


if __name__ == "__main__":
    threading.current_thread().name = "MainThread"
    sys.exit(main())
