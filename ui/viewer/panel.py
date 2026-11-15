# -*- coding: utf-8 -*-
"""观看端控制台面板（Qt）：三段式布局 = 左侧频道圆标栏 + 中间列表栏 + 右侧主内容区。

为什么是这套结构（对治的正是 Tk 版的具体观感问题）
----------------------------------------------------
旧面板把 6 张卡片（频道/小队房间/画面源/预览/设置/footer）纵向堆在一个 Toplevel 上：

- **信息平均用力**：三处结构雷同的 `Treeview` 各占一张大卡，用户看不出哪个是主任务。
  现在：预览升为右侧主区的主视觉，频道/房间/画面源压进中间栏的可折叠分组。
- **嵌套边框**：旧版是「窗口底 → 卡片底 → 表格底」三层同族色叠套。现在卡片无边框，
  层级只靠 `tokens` 的三级明度差与间距。
- **无滚动容器**：旧版全仓 `Scrollbar` 零命中，内容超高时 footer 被裁掉、退出按钮
  点不到——这是功能缺陷。现在中间栏与主区各自可滚，footer 固定。
- **紫色用太满**：旧版一屏 4 个紫色按钮。现在全窗只有 1 个 `Primary`。

布局与数据的接缝
------------------
本模块**不持有业务状态**。频道/房间/源的数据由 `ViewerApp` 通过 `set_*` 方法推入，
面板只负责呈现与发信号。这样做的直接理由是测试：35 个测试文件用
`ViewerApp.__new__` 绕过构造并直接绑 `app._tree` 之类的属性——把「呈现」与
「状态」分开后，那些绑定点仍然有效（属性名保持不变），只是内部从 Treeview
换成了自绘行。
"""
import logging

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

import ui.tokens as T
import ui.widgets as W

log = logging.getLogger(__name__)


#: 布局预设（原 viewer.LAYOUT_PRESETS，语义不变：(展示名, 目标宽度, 透明度)）
LAYOUT_PRESETS = {
    "wide": ("大宽屏", 960, 1.0),
    "standard": ("标准", 480, 0.9),
    "minimap": ("小地图", 320, 0.7),
}

#: 透明度可调区间。下界 30% 不是审美选择：Windows 上 alpha=0 的置顶穿透窗
#: 既看不见也点不到，用户只能靠热键盲操作。
ALPHA_MIN = 0.30
ALPHA_MAX = 1.00


class ChannelRailItem(QPushButton):
    """左侧频道圆标（KOOK 的服务器栏语义 → 本工具是"每个频道一个圆点"）。

    为什么不是头像：plan §6 D7 已明确，方向稿里的圆栏画成了成员头像，实际语义
    是频道。这里用「序号」而非头像，并与中间栏的频道行一一对应。
    """

    def __init__(self, index=0, label="", parent=None):
        super().__init__(parent)
        self.setObjectName("RailItem")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(QSize(40, 40))
        self._index = index
        self._full_name = ""
        self._update_text(label)

    def _update_text(self, label):
        """圆标里显示频道名首字，全名放 tooltip。

        为什么不显示序号：截图验证过——圆标写 1/2/3 时，用户无法从"2"看出
        那是哪个频道，两栏之间缺少可读的对应关系。KOOK / OOPZ 这类平台的做法
        是用**频道名首字**（或头像），一眼能认。序号仍保留在 `_index` 里做逻辑
        定位，只是不再占据唯一的视觉锚点。
        """
        name = str(label or "").strip()
        self._full_name = name
        # 首字：中文取一个字，英文/数字取首字符大写
        initial = name[:1].upper() if name else ""
        self.setText(initial or str(self._index + 1))
        self.setToolTip(name or ("频道 %d" % (self._index + 1)))

    def set_index(self, index, label=""):
        self._index = index
        self._update_text(label)

    def channel_index(self):
        return self._index


class ChannelRow(W.ListRow):
    """中间栏的一条频道行：状态点 + 名称 + 帧率/延迟小字。"""

    #: 协议 codec 字节 → 显示名。
    #:
    #: `ViewerApp.get_channels_snapshot()` 给的 `codec` 是 `common.CODEC_H264`（**int**
    #: 0x01）这类协议常量，不是字符串。旧写法直接 `len(codec)`，真实运行时抛
    #: `TypeError: object of type 'int' has no len()`——每次列表刷新都被
    #: `_panel_refresh_list` 的异常兜底吞掉，用户看到的是「频道列表永远是空的」，
    #: 而单测传的是 `"H.264"` 字符串，所以一直是绿的。
    _CODEC_NAMES = {1: "H.264", 2: "HEVC"}

    def __init__(self, index=0, parent=None):
        super().__init__(height=T.ROW_H, parent=parent)
        self.index = index
        self.dot = W.StatusDot("offline")
        self.name_label = W.make_label("", "Body")
        self.meta_label = W.make_label("", "Tiny")

        self.add(self.dot)
        self.add(self.name_label, stretch=1)
        self.add(self.meta_label)

    def update_data(self, name, status, fps, latency, codec=""):
        """增量更新（对齐旧版第 115 条 C4：行数不变时只改变化的行）。

        `codec` 进副标题而不是拼进名称：名称是主信息，编码是"这条流怎么编的"，
        属于解释性细节。截图验证过，拼成"HEVC·小队主服"会让名称列挤成一团。

        `codec` 兼容三种入参：协议常量（int，生产路径）、已格式化的名字
        （str，测试与截图脚本）、空值。**不能只按字符串处理**——见 `_CODEC_NAMES`。
        """
        self.dot.set_state(status)
        if self.name_label.text() != name:
            self.name_label.setText(name)
        parts = []
        label = self._codec_label(codec)
        if label:
            parts.append(label)
        if fps > 0:
            parts.append("%dfps" % round(fps))
            if latency > 0:
                parts.append("%dms" % round(latency))
        elif latency > 0:
            parts.append("%dms" % round(latency))
        meta = " · ".join(parts) if parts else "-"
        if self.meta_label.text() != meta:
            self.meta_label.setText(meta)


    @classmethod
    def _codec_label(cls, codec):
        """把 codec 归一成副标题里那一小段文字；无编码返回空串。

        三种入口都要认：
        - `int`：协议常量（`CODEC_H264=1` / `CODEC_HEVC=2`），**生产路径走这个**；
        - `str`：已格式化的名字（截图的假数据、部分测试）；
        - 其余（None/0/空）：视为"还没协商出编码"，不出这一段。
        """
        if not codec:
            return ""
        if isinstance(codec, int):
            return cls._CODEC_NAMES.get(codec, "编码%d" % codec)
        text = str(codec)
        return text.upper() if len(text) <= 5 else text


class SimpleRow(W.ListRow):
    """通用亮条行：状态点 + 主文字 + 次文字（用于房间成员与画面源）。"""

    def __init__(self, height=None, parent=None):
        super().__init__(height=height or T.ROW_H, parent=parent)
        self.dot = W.StatusDot("offline")
        self.primary = W.make_label("", "Body")
        self.secondary = W.make_label("", "Tiny")
        self.add(self.dot)
        self.add(self.primary, stretch=1)
        self.add(self.secondary)

    def update_data(self, text, status="offline", secondary=""):
        self.dot.set_state(status)
        if self.primary.text() != text:
            self.primary.setText(text)
        if self.secondary.text() != secondary:
            self.secondary.setText(secondary)


class PreviewSurface(QFrame):
    """主内容区的预览画面（唯一的主视觉）。

    直接绘制 QPixmap：不用 QLabel，是为了在"尚无画面"时能自己画空状态文字，
    而不必在 QLabel 的 pixmap/text 之间反复切换（那会引发布局跳动）。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("PreviewSurface")
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._pixmap = None
        self._placeholder = "暂无画面"
        self.setStyleSheet("QFrame#PreviewSurface { background: %s; border-radius: %dpx; }"
                          % (T.BG_INPUT, T.RADIUS_MD))

    def set_pixmap(self, pixmap):
        self._pixmap = pixmap
        self.update()

    def clear_pixmap(self, placeholder="暂无画面"):
        self._pixmap = None
        self._placeholder = placeholder
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        if self._pixmap is not None and not self._pixmap.isNull():
            pm = self._pixmap.scaled(
                rect.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            # 居中绘制
            x = rect.x() + (rect.width() - pm.width()) // 2
            y = rect.y() + (rect.height() - pm.height()) // 2
            p.drawPixmap(x, y, pm)
        else:
            p.setPen(QColor(T.FG_TERTIARY))
            font = p.font()
            font.setPixelSize(T.FS_BODY)
            p.setFont(font)
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._placeholder)
        p.end()


class PanelWindow(QWidget):
    """观看端控制台面板。

    对外信号（由 `ViewerApp` 连接，本模块不直接调业务方法）：
    - `channel_activated(int)`：双击频道行 / 点圆标
    - `channel_add_requested()` / `channel_remove_requested(int)`
    - `share_toggled()`：共享本机屏幕
    - `source_activated(str)`：双击画面源（"local" / "peer:N"）
    - `member_share_requested(str)`：请求某成员开共享
    - `layout_preset_clicked(str)` / `width_changed(int)` / `alpha_changed(float)`
    - `click_through_toggled(bool)` / `topmost_toggled(bool)`
    - `background_pick_requested()`
    - `diagnostics_requested()` / `about_requested()` / `quit_requested()`
    """

    channel_activated = Signal(int)
    channel_add_requested = Signal()
    channel_remove_requested = Signal(int)
    share_toggled = Signal()
    source_activated = Signal(str)
    member_share_requested = Signal(str)
    layout_preset_clicked = Signal(str)
    width_changed = Signal(int)
    alpha_changed = Signal(float)
    click_through_toggled = Signal(bool)
    topmost_toggled = Signal(bool)
    background_pick_requested = Signal()
    diagnostics_requested = Signal()
    about_requested = Signal()
    update_click_requested = Signal()
    quit_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("RootSurface")
        self.setWindowTitle("联机一眼 CoopPeek · 画面控制台")
        self.resize(880, 560)

        self._channel_rows = []
        self._rail_items = []
        self._room_rows = []
        self._source_rows = []
        self._background_pixmap = None
        self._selected_channel = None
        self._selected_source = None
        self._room_name = ""

        self._build()

    # ----------------------------- 构建 -----------------------------

    def _build(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_rail())
        root.addWidget(self._build_sidebar(), stretch=0)
        root.addWidget(self._build_main(), stretch=1)

    def _build_rail(self):
        rail = QFrame(self)
        rail.setObjectName("IconRail")
        rail.setFixedWidth(T.ICON_RAIL_W)
        lay = QVBoxLayout(rail)
        lay.setContentsMargins(0, T.SP_M, 0, T.SP_M)
        lay.setSpacing(T.SP_S)
        lay.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)

        self._rail_container = lay
        # 初始没有任何频道：先放"新建"按钮（频道圆标由 set_channels 动态插入其前）
        self._rail_add_btn = QPushButton("+")
        self._rail_add_btn.setObjectName("IconButton")
        self._rail_add_btn.setFixedSize(QSize(40, 40))
        self._rail_add_btn.setToolTip("添加频道")
        self._rail_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._rail_add_btn.clicked.connect(self.channel_add_requested.emit)
        lay.addWidget(self._rail_add_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(1)
        return rail

    def _build_sidebar(self):
        side = QFrame(self)
        side.setObjectName("Sidebar")
        side.setFixedWidth(T.SIDEBAR_W)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(T.SP_M, T.SP_L, T.SP_M, T.SP_M)
        lay.setSpacing(T.SP_M)

        self._room_title = W.make_label("联机一眼", "Title")
        lay.addWidget(self._room_title)
        self._room_subtitle = W.make_label("画面共享", "Secondary")
        lay.addWidget(self._room_subtitle)
        lay.addSpacing(T.SP_S)

        scroll = W.ScrollArea()
        lay.addWidget(scroll, stretch=1)
        self._sidebar_scroll = scroll

        # 频道分组
        self._group_channels = W.CollapsibleGroup("频道")
        scroll.add(self._group_channels)
        self._channel_empty = W.EmptyState("还没有频道")
        self._group_channels.add(self._channel_empty)

        # 小队房间分组
        self._group_room = W.CollapsibleGroup("小队房间")
        scroll.add(self._group_room)
        self._room_empty = W.EmptyState("房间里还没有其他人")
        self._group_room.add(self._room_empty)
        self._room_share_btn = QPushButton("请求共享")
        self._room_share_btn.setObjectName("Ghost")
        self._room_share_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._room_share_btn.setEnabled(False)
        self._room_share_btn.clicked.connect(self._on_request_share)
        self._group_room.add(self._room_share_btn)

        # 画面源分组
        self._group_sources = W.CollapsibleGroup("画面源")
        scroll.add(self._group_sources)
        self._source_empty = W.EmptyState("只有你的画面")
        self._group_sources.add(self._source_empty)

        # 底部：共享本机屏幕（唯一的 Primary 之外，这个也用 Primary——
        # 它是观看端第二重要的动作，但放在侧栏底部不参与主区焦点竞争）
        self._share_btn = QPushButton("共享本机屏幕")
        self._share_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._share_btn.clicked.connect(self.share_toggled.emit)
        lay.addWidget(self._share_btn)
        return side

    def _build_main(self):
        main = QWidget(self)
        main.setObjectName("RootSurface")
        lay = QVBoxLayout(main)
        lay.setContentsMargins(T.SP_L, T.SP_L, T.SP_L, T.SP_M)
        lay.setSpacing(T.SP_M)

        # 顶部工具行：房间名 + 当前源 + 图标按钮
        top = QHBoxLayout()
        top.setSpacing(T.SP_S)
        self._main_title = W.make_label("", "Title")
        top.addWidget(self._main_title)
        self._main_subtitle = W.make_label("", "Secondary")
        top.addWidget(self._main_subtitle)
        top.addStretch(1)
        self._preview_info = W.make_label("", "Tiny")
        top.addWidget(self._preview_info)
        lay.addLayout(top)

        # 预览：主视觉
        self.preview = PreviewSurface()
        lay.addWidget(self.preview, stretch=1)

        # 底部操作条：布局预设 + 宽度 + 透明度 + 开关
        bar = QFrame(self)
        bar.setObjectName("Card")
        bar_lay = QVBoxLayout(bar)
        bar_lay.setContentsMargins(T.SP_M, T.SP_S, T.SP_M, T.SP_S)
        bar_lay.setSpacing(T.SP_S)

        preset_row = QHBoxLayout()
        preset_row.setSpacing(T.SP_S)
        preset_row.addWidget(W.make_label("布局", "Secondary"))
        self._preset_buttons = {}
        for key, (label, _w, _a) in LAYOUT_PRESETS.items():
            b = QPushButton(label)
            b.setObjectName("Ghost")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self.layout_preset_clicked.emit(k))
            preset_row.addWidget(b)
            self._preset_buttons[key] = b
        preset_row.addStretch(1)
        bar_lay.addLayout(preset_row)

        # 宽度
        w_row = QHBoxLayout()
        w_row.setSpacing(T.SP_S)
        w_row.addWidget(W.make_label("宽度", "Secondary"))
        self._width_slider = QSlider(Qt.Orientation.Horizontal)
        self._width_slider.setRange(160, 960)
        self._width_slider.setValue(480)
        self._width_slider.valueChanged.connect(lambda v: self.width_changed.emit(int(v)))
        w_row.addWidget(self._width_slider, stretch=1)
        self._width_value = W.make_label("480", "Mono")
        self._width_value.setFixedWidth(40)
        self._width_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        w_row.addWidget(self._width_value)
        bar_lay.addLayout(w_row)

        # 透明度
        a_row = QHBoxLayout()
        a_row.setSpacing(T.SP_S)
        a_row.addWidget(W.make_label("透明度", "Secondary"))
        self._alpha_slider = QSlider(Qt.Orientation.Horizontal)
        self._alpha_slider.setRange(int(ALPHA_MIN * 100), int(ALPHA_MAX * 100))
        self._alpha_slider.setValue(90)
        self._alpha_slider.valueChanged.connect(
            lambda v: self.alpha_changed.emit(float(v) / 100.0))
        a_row.addWidget(self._alpha_slider, stretch=1)
        self._alpha_value = W.make_label("90%", "Mono")
        self._alpha_value.setFixedWidth(40)
        self._alpha_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        a_row.addWidget(self._alpha_value)
        bar_lay.addLayout(a_row)

        lay.addWidget(bar)

        # footer：状态 + 按钮（固定，不参与滚动——这是旧版最大的一处可达性缺陷）
        footer = QHBoxLayout()
        footer.setSpacing(T.SP_S)
        self._status_label = W.make_label("就绪", "Secondary")
        self._status_label.setWordWrap(False)
        footer.addWidget(self._status_label, stretch=1)

        # 第 9 轮：发现新版时这个按钮才出现，点开 release 页面。
        # 迁移到 Qt 时它曾缺失（只剩状态栏一句"有新版"），用户看到提示却没有入口可点。
        self._update_btn = QPushButton("下载新版")
        self._update_btn.setObjectName("Primary")
        self._update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_btn.clicked.connect(self.update_click_requested.emit)
        self._update_btn.setVisible(False)
        footer.addWidget(self._update_btn)

        self._diag_btn = QPushButton("一键诊断")
        self._diag_btn.setObjectName("Ghost")
        self._diag_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._diag_btn.clicked.connect(self.diagnostics_requested.emit)
        footer.addWidget(self._diag_btn)

        self._about_btn = QPushButton("关于")
        self._about_btn.setObjectName("Ghost")
        self._about_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._about_btn.clicked.connect(self.about_requested.emit)
        footer.addWidget(self._about_btn)

        self._quit_btn = QPushButton("退出")
        self._quit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._quit_btn.clicked.connect(self.quit_requested.emit)
        footer.addWidget(self._quit_btn)
        lay.addLayout(footer)

        return main

    # ------------------------- 背景图（D1） -------------------------

    def set_background_pixmap(self, pixmap):
        self._background_pixmap = pixmap
        self.update()

    def apply_background_image(self, image_path):
        """加载并铺满背景图（D1 自选背景图），返回是否成功。

        复用 `overlay.paint_background` 的裁切 + 遮罩逻辑：两处各写一份的话，
        遮罩强度一旦调整就会出现"悬浮窗和面板深浅不一致"。
        """
        from PySide6.QtCore import Qt as _Qt
        from PySide6.QtGui import QColor, QPainter, QPixmap

        if not image_path:
            return False
        try:
            src = QPixmap(image_path)
            if src.isNull():
                log.info("面板背景图无法加载，回退纯色：%s", image_path)
                return False
            scaled = src.scaled(
                self.size(),
                _Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                _Qt.TransformationMode.SmoothTransformation,
            )
            canvas = QPixmap(self.size())
            canvas.fill(QColor(T.BG_DEEP))
            p = QPainter(canvas)
            x = (scaled.width() - canvas.width()) // 2
            y = (scaled.height() - canvas.height()) // 2
            p.drawPixmap(-x, -y, scaled)
            p.fillRect(canvas.rect(),
                       QColor(11, 11, 15, int(round(T.BG_IMAGE_MASK_ALPHA * 255))))
            p.end()
            self.set_background_pixmap(canvas)
            return True
        except Exception:
            log.info("面板背景图处理失败，回退纯色", exc_info=True)
            return False

    def set_topmost(self, on):
        """面板置顶开关（对齐旧版 `panel.attributes("-topmost", ...)`）。

        Qt 改窗口标志会**重建原生窗口**，已显示时必须重新 show，否则窗口会消失
        ——这是与 Tk 最大的一处行为差异，写在这里免得每个调用点各踩一次。
        """
        flags = self.windowFlags()
        if on:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        was_visible = self.isVisible()
        self.setWindowFlags(flags)
        if was_visible:
            self.show()

    def position_left_of(self, overlay):
        """把面板摆到悬浮窗左侧并整屏可见（对齐旧版 `_panel_layout` 的意图）。

        旧版三个不变量在这里保留：
        - 优先放在悬浮窗左边（`WIDTH_MARGIN` 的余量语义）；
        - 放不下就翻到左侧边界内（钳制，不贴出屏幕）；
        - 整窗必须留在可用区域内（含任务栏）。
        """
        try:
            from PySide6.QtCore import QPoint
            from PySide6.QtGui import QGuiApplication

            screen = QGuiApplication.primaryScreen()
            if screen is None:
                return
            geo = screen.availableGeometry()
            ogeo = overlay.frameGeometry()
            w, h = self.width(), self.height()
            x = ogeo.left() - w - T.SP_M
            if x < geo.left():
                x = geo.left()
            y = ogeo.top()
            if y + h > geo.bottom():
                y = max(geo.top(), geo.bottom() - h)
            self.move(QPoint(int(x), int(y)))
        except Exception:
            log.debug("面板让位定位失败", exc_info=True)

    def paintEvent(self, event):
        """主内容区背景：纯色分层（默认）或自选背景图 + 固定遮罩。

        遮罩强度不开放给用户调：调低了文字会不可读，那不是"个性化"，
        是把界面弄坏（plan §6 D1 已明确）。
        """
        p = QPainter(self)
        if self._background_pixmap is not None:
            p.drawPixmap(self.rect(), self._background_pixmap)
        else:
            p.fillRect(self.rect(), QColor(T.BG_BASE))
        p.end()
        super().paintEvent(event)

    # ------------------------- 数据推送 -------------------------

    def set_channels(self, snapshot, active_idx=0):
        """刷新频道列表。`snapshot` 为 `ViewerApp.get_channels_snapshot()` 的结果。"""
        n = len(snapshot)
        self._sync_count(self._channel_rows, n, lambda i: ChannelRow(i, self._group_channels))
        self._attach_rows(self._channel_rows, self._group_channels)
        self._sync_rail(n)

        for i, item in enumerate(snapshot):
            # 编码类型不再拼进名称：截图验证过"HEVC·小队主服"这种拼接会让名称列
            # 挤成一团，也破坏了"名称是主信息"的层级。编码走副标题（ChannelRow
            # 的第二行小字），名称列只放频道名。
            name = item.get("name", "")
            self._channel_rows[i].update_data(
                name,
                item.get("status", "offline"),
                float(item.get("fps") or 0),
                float(item.get("latency") or 0),
                item.get("codec") or "",
            )
            self._channel_rows[i].set_selected(self._selected_channel == i)

        # 活动频道在圆标栏里高亮，并把**频道名**带给圆标（圆标显示首字）
        for i, btn in enumerate(self._rail_items):
            btn.setChecked(i == active_idx)
            if i < n:
                btn.set_index(i, snapshot[i].get("name", ""))

        self._channel_empty.setVisible(n == 0)
        if self._selected_channel is not None and n:
            self._selected_channel = min(self._selected_channel, n - 1)

    def _sync_count(self, rows, count, factory):
        """把行列表调整到 count 条：多的删、少的新建。

        与旧版「全删全建」不同：这里只在**数量**变化时增删，数量不变时由调用方
        增量更新行内容——滚动位置与选中态因此不会每 500ms 被拽动（第 115 条）。
        """
        while len(rows) > count:
            row = rows.pop()
            row.setParent(None)
            row.deleteLater()
        while len(rows) < count:
            row = factory(len(rows))
            row.activated.connect(lambda r=row: self._on_channel_activated(r))
            rows.append(row)

    def _attach_rows(self, rows, group):
        """把行控件挂进分组并保证顺序。

        为什么必须由内部自动调用：行控件创建后若不上屏，界面会"有数据但什么都不显示"，
        而且是静默的——这类"忘了调一个方法"的缺陷在 UI 上极难发现。
        因此挂载一律在 set_* 内部完成，不暴露成需要调用方记得调的方法。
        """
        layout = group.body_layout()
        for row in rows:
            if row.parent() is not group:
                row.setParent(group)
            if layout.indexOf(row) < 0:
                layout.addWidget(row)

    def _sync_rail(self, count):
        while len(self._rail_items) > count:
            btn = self._rail_items.pop()
            btn.setParent(None)
            btn.deleteLater()
        while len(self._rail_items) < count:
            idx = len(self._rail_items)
            btn = ChannelRailItem(idx, idx + 1)
            btn.clicked.connect(lambda _=False, i=idx: self.channel_activated.emit(i))
            # 插在"+"按钮之前
            self._rail_container.insertWidget(idx, btn, alignment=Qt.AlignmentFlag.AlignHCenter)
            self._rail_items.append(btn)

    def set_room(self, members, room_name=""):
        """刷新小队房间成员。`members` 为 (id, 名称, 状态, 补充文字) 的序列。"""
        self._room_name = room_name or ""
        self._room_title.setText(self._room_name or "联机一眼")
        self._main_title.setText(self._room_name or "画面控制台")

        n = len(members)
        while len(self._room_rows) > n:
            row = self._room_rows.pop()
            row.setParent(None)
            row.deleteLater()
        while len(self._room_rows) < n:
            row = SimpleRow(parent=self._group_room)
            row.activated.connect(lambda r=row: self._on_member_activated(r))
            self._room_rows.append(row)

        self._attach_rows(self._room_rows, self._group_room)
        # strict=False：上面已按 len(members) 建好等长的行，此处长度必然一致；
        # 真不一致时宁可少更新一行，也不要在主线程抛异常把整个面板刷新打断。
        for row, (mid, name, state, extra) in zip(self._room_rows, members, strict=False):
            row.update_data(name, state, extra)
            row.setProperty("member_id", mid)

        self._room_empty.setVisible(n == 0)

    def set_sources(self, sources, current="local"):
        """刷新画面源列表。`sources` 为 (id, 名称, 说明, 是否正在观看) 序列。"""
        n = len(sources)
        while len(self._source_rows) > n:
            row = self._source_rows.pop()
            row.setParent(None)
            row.deleteLater()
        while len(self._source_rows) < n:
            row = SimpleRow(parent=self._group_sources)
            row.activated.connect(lambda r=row: self._on_source_activated(r))
            self._source_rows.append(row)

        self._attach_rows(self._source_rows, self._group_sources)
        for row, (sid, name, desc, watching) in zip(self._source_rows, sources, strict=False):
            row.update_data(name, "online" if watching else "offline", desc)
            row.setProperty("source_id", sid)
            row.set_selected(sid == current)
        self._source_empty.setVisible(n == 0)

    def set_status(self, text, error=False):
        """底部状态文字。error 时用错误色（对齐旧版 `_panel_set_status(text, error)`）。"""
        self._status_label.setText(text)
        self._status_label.setObjectName("AccentText" if error else "Secondary")
        self._status_label.style().unpolish(self._status_label)
        self._status_label.style().polish(self._status_label)

    def set_update_hint(self, msg):
        """发现新版时显示「下载新版」按钮；msg 为空则收起。

        为什么不把整段提示塞进状态栏：状态栏是单行，右侧还挤着三个按钮，
        含 URL 的整段文字会被截到看不见（第 9 轮已踩过）。地址交给按钮，
        状态栏只留人话部分。
        """
        hint = msg or ""
        self._update_btn.setVisible(bool(hint))
        self._update_btn.setToolTip(hint)

    def set_share_state(self, sharing):
        self._share_btn.setText("停止共享" if sharing else "共享本机屏幕")

    def set_width_value(self, value):
        self._width_slider.blockSignals(True)
        self._width_slider.setValue(int(value))
        self._width_slider.blockSignals(False)
        self._width_value.setText(str(int(value)))

    def set_alpha_value(self, alpha):
        pct = int(round(float(alpha) * 100))
        self._alpha_slider.blockSignals(True)
        self._alpha_slider.setValue(pct)
        self._alpha_slider.blockSignals(False)
        self._alpha_value.setText("%d%%" % pct)

    def set_preview_pixmap(self, pixmap, info=""):
        self.preview.set_pixmap(pixmap)
        if self._preview_info.text() != info:
            self._preview_info.setText(info)

    def set_preview_text(self, text, info=""):
        self.preview.clear_pixmap(text)
        if self._preview_info.text() != info:
            self._preview_info.setText(info)

    # ------------------------- 交互 -------------------------

    def _on_channel_activated(self, row):
        idx = self._channel_rows.index(row) if row in self._channel_rows else row.index
        self._selected_channel = idx
        self.channel_activated.emit(int(idx))

    def _on_member_activated(self, row):
        mid = row.property("member_id")
        if mid:
            self.member_share_requested.emit(str(mid))

    def _on_source_activated(self, row):
        sid = row.property("source_id")
        if sid:
            self._selected_source = sid
            self.source_activated.emit(str(sid))

    def _on_request_share(self):
        # 侧栏的「请求共享」作用于当前选中成员；未选中时按钮本就 disabled
        self.member_share_requested.emit("")

    def selected_channel(self):
        return self._selected_channel

    def selected_source(self):
        return self._selected_source
