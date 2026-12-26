# -*- coding: utf-8 -*-
"""观看端入口 viewer.py 的 --smoke-test 非阻塞自检路径单元测试。"""

from __future__ import annotations

import copy
import importlib.util
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from cooppeek.core.config import DEFAULT_CONFIG
from cooppeek.ui.viewer_app import ViewerApp

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_viewer_entry_module() -> ModuleType:
    """从仓库根加载 viewer.py，避免 unittest discover -s tests 时与 tests/viewer 包重名冲突。"""
    viewer_path = _REPO_ROOT / "viewer.py"
    spec = importlib.util.spec_from_file_location("_cooppeek_viewer_entry", viewer_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


viewer = _load_viewer_entry_module()


def setUpModule() -> None:
    if QApplication.instance() is None:
        QApplication([])


class TestViewerSmokeTestEntry(unittest.TestCase):
    def test_main_smoke_test_returns_zero_without_exec_channels_or_hotkeys(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["viewer"]["channels"] = [
            {"id": "ch1", "name": "队友1", "addr": "127.0.0.1:5700", "enabled": True}
        ]
        created_apps: list[ViewerApp] = []
        shutdown_apps: list[ViewerApp] = []
        init_kwargs: list[dict[str, object]] = []
        orig_init = ViewerApp.__init__
        orig_shutdown = ViewerApp.shutdown

        def spy_init(self_app: ViewerApp, *args: object, **kwargs: object) -> None:
            init_kwargs.append(dict(kwargs))
            orig_init(self_app, *args, **kwargs)  # type: ignore[arg-type]
            created_apps.append(self_app)

        def spy_shutdown(self_app: ViewerApp) -> None:
            shutdown_apps.append(self_app)
            orig_shutdown(self_app)

        with (
            patch.object(viewer, "load_config", return_value=cfg),
            patch.object(viewer, "setup_logger"),
            patch.object(viewer, "install_excepthooks") as mock_hooks,
            patch.object(viewer, "hand_over_to_qt", return_value=True) as mock_dpi,
            patch("PySide6.QtWidgets.QApplication.exec") as mock_exec,
            patch.object(ViewerApp, "__init__", spy_init),
            patch.object(ViewerApp, "shutdown", spy_shutdown),
        ):
            rc = viewer.main(["--smoke-test"])

        self.assertEqual(rc, 0)
        mock_exec.assert_not_called()
        mock_dpi.assert_called_once()
        mock_hooks.assert_called_once()
        self.assertIsNone(mock_hooks.call_args.kwargs.get("on_error"))

        self.assertEqual(len(created_apps), 1)
        self.assertEqual(init_kwargs[0].get("auto_start_channels"), False)
        self.assertEqual(init_kwargs[0].get("enable_hotkeys"), False)
        app = created_apps[0]
        self.assertIsNone(app._hotkeys)
        self.assertTrue(app._shutting_down)
        # auto_start_channels=False 时不会为已配置频道启动工作线程
        for ch in app.controller.channels:
            self.assertFalse(ch._running)
        self.assertEqual(shutdown_apps, [app])

    def test_main_smoke_test_raises_when_pyav_unavailable(self) -> None:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        with (
            patch.object(viewer, "load_config", return_value=cfg),
            patch.object(viewer, "setup_logger"),
            patch.object(viewer, "install_excepthooks") as mock_hooks,
            patch.object(viewer, "hand_over_to_qt", return_value=True),
            patch("PySide6.QtWidgets.QApplication.exec") as mock_exec,
            patch("cooppeek.media.codec._AV_AVAILABLE", False),
            self.assertRaisesRegex(RuntimeError, "PyAV"),
        ):
            viewer.main(["--smoke-test"])

        mock_exec.assert_not_called()
        mock_hooks.assert_called_once()
        self.assertIsNone(mock_hooks.call_args.kwargs.get("on_error"))


if __name__ == "__main__":
    unittest.main()
