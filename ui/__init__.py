# -*- coding: utf-8 -*-
"""CoopPeek UI 包（v2.1：Tk → PySide6）。

分包范围只限界面层。业务模块仍是平铺的独立模块（`viewer.py` / `host.py` /
`common.py` …），它们通过 `import ui.xxx` 使用界面，反过来本包**不得**在模块级
import 业务模块——那会形成循环依赖，且 `host --console` 的纯命令行模式会被
意外拖入 UI 依赖链。
"""

__all__ = ["tokens", "theme", "widgets"]
