# -*- coding: utf-8 -*-
"""观看端悬浮窗（Qt 版）：无边框、置顶、鼠标穿透、可拖动，显示实时画面。

为什么单独成模块、且是本轮风险最高的一处
--------------------------------------------
Tk 版本把「窗口置顶 / 无边框 / 透明度 / 穿透 / 贴图」全部压在 `ViewerApp._build_ui`
里，与面板、网络、热键同处一个 5000 行文件。迁到 Qt 后这些能力**逐一换成了不同的
API**（`attributes("-topmost")` → `WindowStaysOnTopHint`，
`overrideredirect` → `FramelessWindowHint`，`ImageTk.PhotoImage` → `QPixmap`），
每一处都可能悄悄改变行为。因此单独一个文件、并在注释里逐条记下**必须保持不变量的
既有修复**（ui-012 / ui-014 / ui-031 / ui-043 / 第 98 条），后续维护者能直接对照。

线程约束（比 Tk 更严格）
--------------------------
Qt 的 QWidget **只能**在主线程操作。Tk 时代对工作线程碰控件只是"未定义行为"，
Qt 下是**随机崩溃**（且常在退出时崩、被误当成别的问题）。本模块所有方法都假定
调用方在主线程；`show_frame` 由主线程的 poll 驱动，不做任何跨线程投递。
"""
import logging
import time

import numpy as np
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

import ui.tokens as T

log = logging.getLogger(__name__)

#: 贴边余量（px）
EDGE_MARGIN = 10
#: 画面高度上限相对屏高的保留量（ui-043：任务栏 + 余量）
SCREEN_H_RESERVE = 80
#: 绘制失败日志的节流间隔（ui-012：首帧全量 traceback，之后每 10 秒汇总一条）
DRAW_FAIL_WARN_INTERVAL_S = 10.0


class OverlayWindow(QWidget):
    """置顶无边框悬浮窗：画面上方/下方是状态叠加行，整体可拖动。

    公开属性（与 Tk 版同名，测试按名取用）：
    - `label`：画面承载 QLabel；`status_overlay`：状态叠加行 QLabel
    - `has_frame`：是否已显示过真实画面
    """

    def __init__(self, title="", parent=None):
        super().__init__(parent)
        # Frameless + 置顶 + 不进任务栏（工具窗口语义与旧版 overrideredirect 一致）
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setStyleSheet("background: #000000;")

        self._display_width = 480
        self._alpha = 0.9
        self._click_through = False
        self._user_moved = False
        self._drag_origin = None
        self._drag_window_pos = None

        # 绘制失败节流状态（ui-012）
        self._draw_fails = 0
        self._draw_fail_warn_at = 0.0

        # 第 98 条：尺寸未变时跳过重新定位
        self._last_pos_size = None
        self._photo = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self.label = QLabel(title, self)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet("background: #000000; color: #ffffff;")
        self.label.setWordWrap(True)
        lay.addWidget(self.label)

        self.status_overlay = QLabel("-", self)
        self.status_overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_overlay.setStyleSheet(
            "background: #000000; color: %s; font-size: %dpx;" % (T.FG_PRIMARY, T.FS_SMALL)
        )
        lay.addWidget(self.status_overlay)

        self.has_frame = False
        self._last_text = None
        self._last_status_text = None

        self.set_display_width(self._display_width)
        self.set_alpha(self._alpha)

    # ------------------------- 外观参数 -------------------------

    def set_display_width(self, value):
        """设置画面显示宽度（会被屏宽夹紧，见 `fit_display_width`）。"""
        self._display_width = int(value)
        self.setMinimumWidth(int(value))

    def display_width(self):
        return self._display_width

    def set_alpha(self, value):
        """设置窗口不透明度。

        用 `setWindowOpacity` 而非 QSS 的 rgba：后者只影响绘制，无法让整个窗口
        （含子控件）一起变透明，且鼠标穿透时视觉上仍会"挡住"后面。
        """
        self._alpha = float(value)
        self.setWindowOpacity(self._alpha)

    def alpha(self):
        return self._alpha

    # ------------------------- 鼠标穿透 -------------------------

    def set_click_through(self, enabled):
        """切换鼠标穿透。

        Qt 的 `WindowTransparentForInput` 只能在窗口显示状态切换时生效，
        所以这里用 setWindowFlag 重设后再 show 一次，并把 `_user_moved` 保住，
        免得重设标志把窗口位置重置回原点。
        """
        enabled = bool(enabled)
        if enabled == self._click_through:
            return
        self._click_through = enabled
        was_visible = self.isVisible()
        pos = self.pos()
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, enabled)
        if was_visible:
            self.show()
            self.move(pos)      # 重设 WindowFlag 会重建原生窗口：位置必须显式恢复

    def click_through(self):
        return self._click_through

    # ------------------------- 定位 -------------------------

    def _screen_geometry(self):
        """取当前指针所在屏幕（拿不到时退回主屏）。

        用多屏几何而不是主屏：旧版用 `winfo_screenwidth()` 恒指主屏，
        在副屏工作时悬浮窗会被定位到主屏右上角（用户以为"窗口跑丢了"）。
        """
        screen = QGuiApplication.screenAt(self.pos()) or QGuiApplication.primaryScreen()
        if screen is None:
            return None
        return screen.availableGeometry()

    def float_max_height(self):
        """画面允许的最大高度（ui-043：屏高减去边距与任务栏余量）。"""
        geo = self._screen_geometry()
        if geo is None:
            return 10000
        return max(120, geo.height() - SCREEN_H_RESERVE)

    def position_top_right(self):
        """定位到屏幕右上角；已判尺寸则同步让面板重新让位。"""
        geo = self._screen_geometry()
        if geo is None:
            return
        # ui-014：宽度取「窗口当前宽 / 画面请求宽 / 状态叠加行请求宽」三者最大——
        # 长队名或 P95 会把叠加行撑宽，只看画面宽会把悬浮窗推出屏幕右缘。
        w = max(
            self.width(),
            self.label.sizeHint().width() if self.label is not None else 0,
            self.status_overlay.sizeHint().width() if self.status_overlay is not None else 0,
        )
        if w <= 0:
            w = self._display_width
        x = geo.right() - w - EDGE_MARGIN
        y = geo.top() + EDGE_MARGIN
        self.move(int(x), int(y))
        self._last_pos_size = None       # 位置变了，下一帧允许重新判定尺寸

    def float_rect(self):
        """返回 (left, top, right, bottom)；尺寸未知时 None。"""
        g = self.geometry()
        if g.width() <= 0 or g.height() <= 0:
            return None
        return g.left(), g.top(), g.right(), g.bottom()

    # ------------------------- 绘制 -------------------------

    def show_frame(self, frame_bgr, serial=None):
        """显示一帧 BGR ndarray。返回是否绘制成功。

        **关键的性能与正确性点**：`QImage` 可以直接包住 numpy 的缓冲区（零拷贝），
        但那样 QImage 的生命周期就绑在 ndarray 上。如果只 setPixmap 而不深拷贝，
        ndarray 被下一帧复用时，屏幕上会出现"撕裂/花屏"（而帧率看起来正常，
        极难定位）。因此这里**必须** `QPixmap.fromImage()` 做一次深拷贝再释放引用。

        缩放用 `Qt.SmoothTransformation`；旧版用 `cv2.INTER_AREA`（下采样抗锯齿），
        两者在缩小场景下观感接近，但 Qt 侧省掉了 cvtColor 一次全幅拷贝。
        """
        if self.label is None:
            return False
        try:
            h, w = frame_bgr.shape[:2]
            if w <= 0 or h <= 0:
                return False

            disp_w = int(self._display_width)
            new_h = max(1, int(round(h * disp_w / float(w))))
            # ui-043 的约束对象是**窗口总高**，不是画面高：窗口 = 画面 + 状态叠加行，
            # 只按画面算会在状态行占 11px 时整体溢出（实测 400x2000 画面按 720 算，
            # 窗口到 731、越出屏幕下缘）。这里先把状态行的高度预留出来。
            status_h = self.status_overlay.height() if self.status_overlay is not None else 0
            max_h = max(120, self.float_max_height() - int(status_h))
            if new_h > max_h:
                # ui-043：竖长采集区（region 400x2000）或 display_width 手改到 4096 时，
                # 窗口高会到数千像素、越出屏幕下缘。按同一比例同时收窄宽度，保持不变形。
                #
                # 必须**循环收敛**而不是只算一轮：`disp_w` 有 64 的下限（太窄就看不见
                # 内容了），而极端竖长比下单轮会被这个下限卡住——实测 200x4000 的画面
                # 按 720 屏高算，一轮把 disp_w 压到 64 下限，反算 new_h 仍是 1280，
                # 依旧超上限。只算一轮在常见比例下看不出问题，遇到竖屏/竖窗采集就失效。
                fit = max_h / float(new_h)
                disp_w = max(64, int(disp_w * fit))
                new_h = max(1, int(round(h * disp_w / float(w))))
                while new_h > max_h and disp_w > 1:
                    # 仍未收敛：继续等比收窄。比率取 0.95 留余量，避免 int() 取整后
                    # 在原地打转（例如每次只掉 1px，几十轮才到位）。
                    disp_w = max(1, int(disp_w * 0.95))
                    new_h = max(1, int(round(h * disp_w / float(w))))

            # BGR888 直接由 QImage 解析，跳过 cv2.cvtColor 的全幅转换。
            #
            # **必须先确保 C 连续**（真实窗口实测，2026-11-13）：PyAV 的
            # `VideoFrame.to_ndarray()` 返回的是按 AVFrame 行对齐（通常 32 字节）
            # 的二维数组，`strides[0]` 往往大于 `w*3` —— 这种数组**不满足 Python
            # buffer 协议的 C 连续要求**，而 QImage 的这个构造函数走的是 buffer
            # 协议，于是直接抛：
            #   BufferError: underlying buffer is not C-contiguous
            # 表现为「画面一帧都画不出来」，日志里 10 秒刷 667 条绘制失败。
            # 更阴险的是：`w*3 % 32 == 0` 的宽度（如 1920 对应 5760）**恰好连续**，
            # 所以本机 1920x1080 全屏采集时看不出问题，换个采集区域或非对齐宽度
            # 才炸——单测与离屏渲染完全覆盖不到，只有真实窗口 + 真实解码才暴露。
            #
            # `np.ascontiguousarray` 在不连续时做一次拷贝、已连续时原样返回（零成本），
            # 所以对对齐宽度没有性能损失。
            #
            # **必须把结果绑到独立名字上再留给 QImage 用**：QImage 的这个构造函数
            # 不拷贝内存，只持指针；如果写成 `frame_bgr = np.ascontiguousarray(...)`
            # 后 `frame_bgr` 又被后续赋值覆盖，那份新缓冲区就没人持有了，QImage 变成
            # 悬空指针——实测表现为 `img.scaled()` 处 **access violation 直接崩进程**
            # （faulthandler 定位到 scaled 那一行，看起来像 Qt 的 bug，实际是内存被回收）。
            # 下面 `_hold` 活到方法结束，正好覆盖 QImage 的全部使用期。
            _hold = None if frame_bgr.flags.c_contiguous else np.ascontiguousarray(frame_bgr)
            src = frame_bgr if _hold is None else _hold
            # 把 BGR 数据送进 QImage。
            #
            # **不能走 `QImage(ptr/bytes, w, h, bpl, Format_BGR888)` 这个构造**：
            # 它在 PySide6 下不持有 Python 侧的所有权，只记裸指针。实测
            # （2026-11-13，真实窗口 + 真实解码）854x480 这种"行字节数 2562 不是
            # 4 的倍数"的宽度上，后续任一次读像素（copy / scaled / fromImage）
            # 都会触发 **access violation 直接崩进程**，崩溃点在三个调用之间随
            # 代码改动漂移——典型的悬空/越界指针，try/except 兜不住（那已经不是
            # Python 异常了），日志里只剩一句"程序异常退出"。
            #
            # 正确姿势：让 QImage **自己分配内存**（`QImage(w,h,fmt)`），再用
            # `bits()` 把像素写进去。这样缓冲区归 QImage 所有，生命周期问题消失。
            #
            # 必须**逐行**拷贝：QImage 的 `bytesPerLine()` 会做 4 字节对齐
            # （854*3=2562 → 2564），整块 memcpy 会让每行错位 2 字节、画面斜切。
            img = QImage(w, h, QImage.Format.Format_BGR888)
            if img.isNull():
                return False
            bpl = img.bytesPerLine()
            row_bytes = w * 3
            # `src` 是 (h, w, 3) 的三通道 BGR；展平成 (h, w*3) 才能按行拷进
            # QImage 的缓冲区（它的行宽以字节计）。
            plane = np.ascontiguousarray(src).reshape(h, row_bytes)
            dst = np.frombuffer(img.bits(), dtype=np.uint8)
            if bpl == row_bytes:
                # 行宽恰好 4 字节对齐（如 1920*3=5760）：整块拷，省掉逐行开销
                dst[:row_bytes * h] = plane.reshape(-1)
            else:
                # 未对齐：QImage 的行里带填充字节，必须逐行写到正确的行起点
                dst.reshape(h, bpl)[:, :row_bytes] = plane
            del dst, plane
            # 赋值给新名字而非覆盖：`img` 要活到方法结束（见下）。
            if (disp_w, new_h) != (w, h):
                scaled = img.scaled(
                    disp_w, new_h,
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            else:
                scaled = img
            # 深拷贝成 QPixmap：此刻起与 ndarray 缓冲解绑
            pix = QPixmap.fromImage(scaled)
            self.label.setPixmap(pix)
            self._photo = pix            # 持引用，避免被立即回收
            self.has_frame = True
            self._last_text = None

            # ui-043 的落地：把算出来的 disp_w/new_h **真正应用到窗口**。
            #
            # 这一步在 Tk 版是隐式的——`label.pack()` 之后窗口跟着图片内容涨。
            # Qt 的 QLabel 不会自己把窗口撑开（窗口尺寸由布局 + minimumWidth
            # 决定），必须显式下发。漏掉这步的表现：竖长画面算出了正确的
            # 64x1280 pixmap，窗口却停在 480x1291。
            #
            # 只在**尺寸真的变了**时才 resize（第 98 条）：60fps 下每帧 resize
            # 会让 Qt 反复重排布局，与解码抢主线程。
            want_w, want_h = int(disp_w), int(new_h) + int(status_h)
            if (want_w, want_h) != (self.width(), self.height()):
                # 宽度约束跟着画面走：minimumWidth 只当"下限"，不锁死上限，
                # 否则状态行被长队名撑宽时（ui-014）窗口无法跟着变宽。
                self.setMinimumWidth(want_w)
                self.resize(want_w, want_h)

            if not self._user_moved:
                # 第 98 条：窗口位置只取决于尺寸。尺寸未变则跳过重新定位，
                # 否则 60fps 下每帧都做一次屏幕查询 + move()，与解码抢主线程。
                size_key = (disp_w, new_h)
                if size_key != self._last_pos_size:
                    self.position_top_right()
                    self._last_pos_size = size_key
            return True
        except Exception as e:
            self._note_draw_failure(e)
            return False

    def _note_draw_failure(self, exc):
        """ui-012：首帧写完整 traceback，之后每 10 秒汇总一条。

        旧实现每帧打整段 traceback 且同步写盘——绘制持续失败时 UI 卡 + 日志爆量，
        把真正的原因淹掉。
        """
        now = time.monotonic()
        self._draw_fails += 1
        if self._draw_fails == 1:
            log.warning("画面绘制失败，跳过该帧: %s", exc, exc_info=True)
            self._draw_fail_warn_at = now
        elif now - self._draw_fail_warn_at >= DRAW_FAIL_WARN_INTERVAL_S:
            log.warning("画面绘制持续失败（近 10 秒 %d 次），最近错误: %s",
                        self._draw_fails - 1, exc)
            self._draw_fail_warn_at = now
            self._draw_fails = 1

    def show_text(self, text):
        """显示占位文字（清掉画面）。文字与状态均未变时跳过重绘。

        第 98 条：**必须作废尺寸缓存**。清图改字后窗口尺寸由文字决定，
        与先前照片的尺寸无关；不作废则下一帧画面恢复时 `size_key` 可能恰好
        等于旧值而跳过定位，窗口停在文字尺寸的位置上（画面被裁或错位）。
        """
        if self.label is None:
            return
        if text == self._last_text and not self.has_frame:
            return
        self._last_text = text
        self.has_frame = False
        self.label.setPixmap(QPixmap())      # 清空 pixmap，否则文字会被旧图遮住
        self.label.setText(text)
        # 尺寸基准已变：下一帧画面必须重新定位，不能沿用照片时期的缓存值
        self._last_pos_size = None
        if not self._user_moved:
            self.position_top_right()

    def update_status_overlay(self, text):
        """刷新状态行。文本未变时跳过（第 98 条同族：每帧 configure 是纯冗余）。"""
        if self.status_overlay is None:
            return
        if text == self._last_status_text:
            return
        self._last_status_text = text
        self.status_overlay.setText(text)
        if not self._user_moved:
            # ui-031：文本变长会改变窗口宽高，必须重新定位——
            # 旧修复只改宽度来源、没改触发条件，结果叠加行变长时窗口仍被推出右缘。
            self.position_top_right()

    # ------------------------- 拖动 -------------------------

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and not self._click_through:
            self._drag_origin = event.globalPosition().toPoint()
            self._drag_window_pos = self.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None and self._drag_window_pos is not None:
            delta = event.globalPosition().toPoint() - self._drag_origin
            self.move(self._drag_window_pos + delta)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_origin is not None:
            # ui-043 同族：单击拖动即视为用户手动摆放，此后不再自动贴右上角。
            # 但必须在"真的移动过"时才置位——旧版单击就置位，用户单击一次
            # （本意是聚焦）就永久失去了自动贴边。
            if self.pos() != self._drag_window_pos:
                self._user_moved = True
        self._drag_origin = None
        self._drag_window_pos = None
        super().mouseReleaseEvent(event)

    def user_moved(self):
        return self._user_moved

    def reset_user_moved(self):
        """复位"用户手动摆放"标记，让悬浮窗重新自动贴右上角。"""
        self._user_moved = False
        self._last_pos_size = None
        self.position_top_right()


#: 悬浮窗显示宽度下限（第 88 条：target_width=1 曾算出宽 0；小于 160 也看不清内容）
WIDTH_MIN = 160
#: 显示宽度上限
WIDTH_MAX = 960
#: 贴右侧让位时从可用宽度里扣除的量（给面板留缝）
WIDTH_MARGIN = 400
#: preferred 不可用时的回退宽度（与 DEFAULT_CONFIG.viewer.display_width 同值）
WIDTH_DEFAULT = 480


def fit_display_width(screen_w, preferred, margin=WIDTH_MARGIN):
    """把想要的显示宽度夹到 [WIDTH_MIN, WIDTH_MAX] 且不超过屏幕可用宽度。

    纯函数（不碰窗口），因此可被单测直接断言——这是把
    `test_panel_float_no_overlap.py` 那类几何断言从 Tk 依赖里解放出来的关键：
    几何计算不该需要真实窗口。

    口径逐字沿用 Tk 版（`viewer.fit_display_width`）：
    - screen_w 不可用（headless / 取屏失败 / 非数字）时不夹屏，只做区间夹紧
    - preferred 不可用时退回 WIDTH_DEFAULT(480)
    - room 小于下限时返回下限（宁可越界，也不要宽度 0 的隐形窗口）
    这些行为已被配置迁移与多份测试依赖，改语义会连带影响启动时的宽度夹紧口径。
    """
    try:
        want = int(preferred)
    except (TypeError, ValueError):
        want = WIDTH_DEFAULT
    want = max(WIDTH_MIN, min(WIDTH_MAX, want))
    try:
        room = int(screen_w) - int(margin)
    except (TypeError, ValueError):
        return want
    if room < WIDTH_MIN:
        return WIDTH_MIN
    return min(want, room)


def paint_background(widget, image_path, mask_alpha=None):
    """把背景图铺满 widget 并叠一层深色遮罩（D1 自选背景图）。

    返回是否成功铺图；失败时调用方应回退纯色，**不得**抛异常打断面板创建
    （与 ui-045「面板 refresh 异常保护」同族口径：装饰性失败不该让功能不可用）。
    """
    if not image_path:
        return False
    try:
        src = QPixmap(image_path)
        if src.isNull():
            log.info("背景图无法加载，回退纯色：%s", image_path)
            return False
        scaled = src.scaled(
            widget.size(),
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        canvas = QPixmap(widget.size())
        canvas.fill(QColor(T.BG_DEEP))
        p = QPainter(canvas)
        # 居中裁切：保持比例铺满，多出的部分从中心对称裁掉
        x = (scaled.width() - canvas.width()) // 2
        y = (scaled.height() - canvas.height()) // 2
        p.drawPixmap(-x, -y, scaled)
        # 遮罩强度写死（tokens.BG_IMAGE_MASK_ALPHA）：调低会让文字不可读，
        # 那不是"个性化"，是把界面弄坏。
        alpha = T.BG_IMAGE_MASK_ALPHA if mask_alpha is None else mask_alpha
        p.fillRect(canvas.rect(), QColor(11, 11, 15, int(round(alpha * 255))))
        p.end()
        widget.set_background_pixmap(canvas)
        return True
    except Exception as e:
        log.info("背景图处理失败，回退纯色：%s", e)
        return False


def global_pos_distance(a, b):
    """两个 QPoint 的曼哈顿距离；供几何判断复用（纯函数，便于单测）。"""
    return abs(a.x() - b.x()) + abs(a.y() - b.y())


def clamp_point_to_screen(point, size):
    """把窗口左上角钳进屏幕可用区域，保证整体可见。

    旧版只做纵向钳制（`_panel_layout` 的 ④），横向把 x 钳到 0 就算完，
    窄屏下窗口右侧仍会越界。这里两个方向都钳。
    """
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return point
    geo = screen.availableGeometry()
    x = max(geo.left(), min(point.x(), geo.right() - size.width()))
    y = max(geo.top(), min(point.y(), geo.bottom() - size.height()))
    return QPoint(int(x), int(y))
