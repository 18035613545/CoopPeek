# -*- coding: utf-8 -*-
"""E2E 信号窗口（PySide6 版）：全屏纯色 + 缓慢移动白色方块（独立进程）。

由 tests/e2e_multiview.py 以子进程启动：`python e2e_signalwin.py <name>`
白色方块按 (2, 1) px/frame 移动并在边界环绕，保证画面持续变化以规避静止门控。
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPaintEvent
from PySide6.QtWidgets import QApplication, QWidget

COLORS: dict[str, str] = {
    "green": "#00e000",
    "red": "#e00000",
    "blue": "#0040e0",
}

BLOCK = 260


class _SignalWindow(QWidget):
    def __init__(self, fill: str) -> None:
        super().__init__(None)
        self._bg = QColor(fill)
        self._bx = 40
        self._by = 60
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        screen = QGuiApplication.primaryScreen()
        geo = screen.geometry() if screen is not None else QRect(0, 0, 1280, 720)
        self.setGeometry(geo)
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self) -> None:
        sw = max(1, self.width())
        sh = max(1, self.height())
        self._bx = (self._bx + 2) % (sw + BLOCK) - BLOCK
        self._by = (self._by + 1) % (sh + BLOCK) - BLOCK
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), self._bg)
        p.fillRect(self._bx, self._by, BLOCK, BLOCK, QColor("#ffffff"))


def main() -> int:
    name = sys.argv[1] if len(sys.argv) > 1 else "green"
    fill = COLORS.get(name, COLORS["green"])
    app = QApplication(sys.argv)
    win = _SignalWindow(fill)
    win.show()
    return int(app.exec())


if __name__ == "__main__":
    sys.exit(main())
