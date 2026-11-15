# -*- coding: utf-8 -*-
"""启动画面（Qt 版）。

为什么这一版必须存在、且时序不能变
----------------------------------
第 133 条（A3）的收益是"双击到可见窗口"这段间隔里不含 cv2/numpy/PIL 的导入。
换成 Qt 后这条约束**不能丢**：`import PySide6.QtWidgets` 本身就 132ms，加上
cv2/av/numpy（数百毫秒）会把上屏推到 1 秒以后。所以本模块遵守两条硬规矩：

1. **只依赖 QtCore/QtGui 的轻量部分，不 import QtWidgets 的重依赖链**。
   本模块仍会用到 QWidget，但调用方必须在 `_load_heavy()` **之前**调用
   `create_splash()`，中间只允许 Python/Qt 自身初始化。
2. **失败静默降级**。启动画面是纯装饰，它抛错绝不能拖死进程——旧版
   `splash.py` 的每条失败路径都收敛成"没有启动画面，程序照常跑"，这里保持一致。

为什么不复用 Tk 版 `splash.py`
------------------------------
Tk 版把"窗口创建 + 主循环 + 图片缩放 + 定时销毁"压在 tkinter 上。Qt 的
QApplication 必须是进程内唯一实例，且**只能由主线程创建**；如果启动画面自己
建 QApplication，后续 UI 再建一个就会直接崩。因此这里的职责被拆成两半：

- `create_splash()`：只造窗口，不碰 QApplication（假定调用方已有 app）。
- `show_splash()`：给"还没有 app"的入口用的便捷包装，返回 app 供后续复用。

窗口尺寸/时长与原版一致（380x120、2000ms），因为用户对启动画面的体感来自这两
个数字，换框架不该顺手改掉。
"""
import logging
import os
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

import ui.tokens as T

log = logging.getLogger(__name__)

#: 极简启动画面尺寸（与原 Tk 版 `_FAST_SIZE` 一致）
FAST_SIZE = (380, 120)
#: 完整启动画面尺寸（有启动图时，与原 Tk 版 `SPLASH_SIZE` 一致）
FULL_SIZE = (480, 300)
#: 自动关闭时长（毫秒，与原 Tk 版 `SPLASH_MS` 一致）
SPLASH_MS = 2000


def _brand_text():
    """产品名 + 版本。`common` 缺失时回退默认值（启动早期 import common 是安全的，
    它是纯标准库模块；这里仍做 getattr 兜底，因为测试会用桩替换 common）。"""
    try:
        import common
    except Exception:
        return "联机一眼"
    name = getattr(common, "APP_NAME", "联机一眼")
    ver = getattr(common, "APP_VERSION", "")
    return "%s v%s" % (name, ver) if ver else name


def _author_text():
    """作者署名。"""
    try:
        import common
    except Exception:
        return "by 西琳"
    return getattr(common, "APP_AUTHOR", "by 西琳")


def splash_image_path():
    r"""启动图路径：冻结运行时优先 `sys._MEIPASS/assets/splash.png`。

    与 Tk 版 `_splash_path()` 同口径：onedir 打包后是 `<程序目录>\_internal\assets`，
    由 spec 的 `datas` 打入；源码运行时回退到程序资源目录。
    """
    try:
        import common
        base = getattr(sys, "_MEIPASS", None) or common.exe_dir()
    except Exception:
        base = getattr(sys, "_MEIPASS", None) or os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "assets", "splash.png")


class SplashWindow(QWidget):
    """无边框置顶启动画面：有启动图则等比缩放显示，否则显示产品名文字。

    为什么用 QWidget 而不是 QSplashScreen
    -------------------------------------
    QSplashScreen 也支持置顶无边框，但它的文字绘制接口只能给一段纯文本，
    排版（产品名 + 版本 + 署名三行、字号阶梯）要靠自己 `drawContents` 重写，
    收益反而归零。直接用普通窗口 + 布局，代码量和可读性都更好。
    """

    def __init__(self, show_image=True, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        # WA_ShowWithoutActivating：启动画面不该抢焦点（用户可能正在切到游戏窗口）
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setStyleSheet("background: %s;" % T.BG_BASE)

        self._timer = None
        self._image_label = None

        size = FULL_SIZE if show_image else FAST_SIZE
        self.resize(*size)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        pixmap = self._load_pixmap() if show_image else None
        if pixmap is not None and not pixmap.isNull():
            self._image_label = QLabel(self)
            self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._image_label.setPixmap(
                pixmap.scaled(size[0], size[1],
                              Qt.AspectRatioMode.KeepAspectRatio,
                              Qt.TransformationMode.SmoothTransformation))
            lay.addWidget(self._image_label)
        else:
            lay.addStretch(1)
            brand = QLabel(_brand_text(), self)
            brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
            brand.setStyleSheet("color: %s; background: transparent;" % T.FG_PRIMARY)
            f = QFont()
            f.setPixelSize(22)
            f.setWeight(QFont.Weight.DemiBold)
            brand.setFont(f)
            lay.addWidget(brand)

            hint = QLabel("正在启动…", self)
            hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hint.setStyleSheet("color: %s; background: transparent;" % T.FG_SECONDARY)
            hf = QFont()
            hf.setPixelSize(T.FS_SMALL)
            hint.setFont(hf)
            lay.addWidget(hint)

            author = QLabel(_author_text(), self)
            author.setAlignment(Qt.AlignmentFlag.AlignCenter)
            author.setStyleSheet("color: %s; background: transparent;" % T.FG_TERTIARY)
            af = QFont()
            af.setPixelSize(T.FS_TINY)
            author.setFont(af)
            lay.addWidget(author)
            lay.addStretch(1)

    def _load_pixmap(self):
        """读启动图；任何失败返回 None（由调用方回退文字版）。"""
        try:
            path = splash_image_path()
            if not os.path.exists(path):
                return None
            pix = QPixmap(path)
            return pix if not pix.isNull() else None
        except Exception:
            log.debug("启动图加载失败，回退文字版", exc_info=True)
            return None

    def center(self):
        """居中到主屏可用区（不含任务栏），越界钳到 0 以上。

        旧版 `_center()` 用屏幕全高居中，任务栏在下方时会略偏下；这里用
        `availableGeometry()` 更准，且不改变原窗口尺寸。
        """
        from PySide6.QtGui import QGuiApplication

        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.x() + max(0, (geo.width() - self.width()) // 2)
        y = geo.y() + max(0, (geo.height() - self.height()) // 2)
        self.move(x, y)

    def start_auto_close(self, ms=SPLASH_MS):
        """排定自动关闭。重复调用以最后一次为准（不会叠出两个定时器）。"""
        if self._timer is not None:
            self._timer.stop()
            self._timer.deleteLater()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timeout)
        self._timer.start(int(ms))

    def _on_timeout(self):
        # 第 86 条的同型清理口：超时后必须真的销毁，否则留一个关不掉
        # （无边框、不在任务栏、置顶）的幽灵窗口，只能杀进程。
        try:
            self.close()
            self.deleteLater()
        except Exception:
            log.debug("启动画面关闭失败", exc_info=True)


def create_splash(show_image=True, auto_close_ms=SPLASH_MS, parent=None):
    """创建并显示启动画面（**调用方必须已有 QApplication**）。

    返回 `SplashWindow`，失败返回 None。调用方拿到的窗口要在 UI 就绪后自行
    `close()`（或依赖 `auto_close_ms` 自动关闭）；两种收尾都安全。
    """
    try:
        win = SplashWindow(show_image=show_image, parent=parent)
        win.center()
        win.show()
        if auto_close_ms:
            win.start_auto_close(auto_close_ms)
        return win
    except Exception:
        # 启动画面失败绝不能影响主程序（与 Tk 版"任何异常静默降级"一致）
        log.debug("启动画面创建失败，跳过", exc_info=True)
        return None


def show_splash(show_image=True, auto_close_ms=SPLASH_MS):
    """便捷入口：确保 QApplication 存在并显示启动画面。

    返回 `(app, splash)`。`app` 必须由调用方继续持有——Qt 只允许一个
    QApplication，后续 UI 要用同一个实例，**不能**再建第二个（会崩）。

    `mode` 说明：本函数用 `QApplication([])` 建 app，因此必须在任何 Qt 窗口
    之前调用；若调用方已有 app，直接调 `create_splash()`。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv if sys.argv else ["cooppeek"])
    return app, create_splash(show_image=show_image, auto_close_ms=auto_close_ms)
