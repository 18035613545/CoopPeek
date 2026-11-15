# -*- coding: utf-8 -*-
"""可复用控件：卡片 / 胶囊 / 状态点 / 列表行 / 滚动容器 / 空状态 / 可点链接。

这些控件的存在理由都是"消除 Tk 时代的某类廉价感"，逐条对应：

- `Card`：旧版三层底色叠套（窗口→卡片→表格）看起来像框套框。这里统一成
  **无边框 + 单一底色 + 圆角**，层级靠 `tokens` 的明度差与间距表达。
- `ListRow`：旧版用 `ttk.Treeview`，列头 + 网格线 + 固定行高是"调试面板"观感的
  主要来源，且做不出圆角悬停。这里改成自绘行，行间留白、悬停整行圆角提亮。
- `StatusDot`：状态色从"大面积高饱和"降到"6px 低饱和圆点"。旧版 `#4ade80` 对
  背景 10.48:1，比正文还亮，抢走了内容注意力。
- `ScrollArea`：旧版两端主窗口**完全没有滚动容器**（全仓 `Scrollbar` 零命中），
  内容超高时 footer 直接被裁掉、退出按钮点不到。这是功能缺陷，不只是观感问题。

线程约束：本模块所有类都是 QWidget 子类，**只能在主线程构造与修改**。
"""
from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

import ui.theme as theme
import ui.tokens as T

# ------------------------------- 文字 -------------------------------


def make_label(text, role="Body", parent=None):
    """按语义角色建 QLabel。role 对应 theme QSS 里的 `QLabel#<role>`。

    用 objectName 而不是逐个 setStyleSheet：逐个写会各自带一份完整样式，
    Qt 要为每个部件解析一遍，几百个标签时累积成肉眼可见的启动延迟；
    统一走全局 QSS 只解析一次。
    """
    lb = QLabel(text, parent)
    lb.setObjectName(role)
    return lb


def elide_label(text, max_width, role="Body", parent=None):
    """超长文字用省略号截断的标签。

    真实数据里队名/地址/用户名都可能很长。旧版靠 Treeview 列宽自然裁切，
    视觉上表现为半个字被切断（比省略号更难看）。这里让 Qt 按像素宽度计算省略号。
    """
    lb = make_label(text, role, parent)
    fm = lb.fontMetrics()
    lb.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, int(max_width)))
    lb.setToolTip(text)
    return lb


# ------------------------------- 卡片 -------------------------------


class Card(QFrame):
    """圆角卡片容器（无边框）。内容通过 `body` 布局添加。"""

    def __init__(self, title="", parent=None):
        super().__init__(parent)
        self.setObjectName("Card")
        self._outer = QVBoxLayout(self)
        # 内边距即"呼吸感"来源：旧版 padx=10/pady=6 偏紧，卡片内容贴着边。
        self._outer.setContentsMargins(T.SP_L, T.SP_M, T.SP_L, T.SP_M)
        self._outer.setSpacing(T.SP_M)

        self.title_label = None
        if title:
            self.title_label = make_label(title, "Heading", self)
            self._outer.addWidget(self.title_label)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(T.SP_S)
        self._outer.addLayout(self.body)

    def add(self, widget):
        self.body.addWidget(widget)
        return widget

    def add_row(self, *widgets, spacing=T.SP_S):
        """把若干控件排成一行；返回该行的 QHBoxLayout 便于继续插入。"""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(spacing)
        for w in widgets:
            if w is None:
                row.addStretch(1)
            elif isinstance(w, int):
                row.addSpacing(w)
            else:
                row.addWidget(w)
        self.body.addLayout(row)
        return row


# ------------------------------- 胶囊 / 状态点 -------------------------------


class Pill(QLabel):
    """状态胶囊：小圆角、低饱和底、极小字号。用于"观看中 / 已过期"这类短状态。"""

    def __init__(self, text="", active=False, parent=None):
        super().__init__(text, parent)
        self.setObjectName("PillOn" if active else "Pill")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

    def set_active(self, active, text=None):
        """切换胶囊语义。改 objectName 后必须 unpolish/polish，否则 Qt 不会重算样式
        （这是 Qt 样式表的一个已知坑：改属性不重新应用）。"""
        self.setObjectName("PillOn" if active else "Pill")
        if text is not None:
            self.setText(text)
        self.style().unpolish(self)
        self.style().polish(self)


class StatusDot(QWidget):
    """6px 状态圆点。

    用自绘而非 QLabel+圆角背景：QLabel 的圆角需要同时设 `border-radius` 与足够
    padding，在 6px 尺寸下会被样式表的边框盒模型撑成椭圆。自绘圆是像素精确的。
    """

    COLORS = {
        "online": T.STATUS_ONLINE,
        "busy": T.STATUS_BUSY,
        "error": T.STATUS_ERROR,
        "offline": T.STATUS_OFFLINE,
    }

    def __init__(self, state="offline", size=None, parent=None):
        super().__init__(parent)
        self._size = int(size or T.STATUS_DOT)
        self._color = QColor(self.COLORS.get(state, T.STATUS_OFFLINE))
        self.setFixedSize(QSize(self._size, self._size))

    def set_state(self, state, tooltip=None):
        self._color = QColor(self.COLORS.get(state, T.STATUS_OFFLINE))
        if tooltip:
            self.setToolTip(tooltip)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setBrush(self._color)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(0, 0, self._size, self._size)
        p.end()


# ------------------------------- 图标按钮 -------------------------------


class IconButton(QPushButton):
    """无背景的图标/文字按钮，仅在悬停时显示底色。

    相比旧版 `tk.Button(bg=COL_CTRL)`：那个在每个按钮上都画一块实心色，
    一排按钮看起来像一排方砖。这里默认透明，视觉上更轻。
    """

    def __init__(self, text="", tooltip="", parent=None):
        super().__init__(text, parent)
        self.setObjectName("IconButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            self.setToolTip(tooltip)
        self.setFlat(True)


# ------------------------------- 可点链接 -------------------------------


class LinkLabel(QLabel):
    """可点击的文字链接（悬停变手型 + 高亮）。

    旧版在 viewer/host_ui 各有实现，且 host 侧的链接写在 `bg=COL_BG` 上，
    放到卡片里就变成一块突兀的深色。这里背景透明，可放在任意层级。
    """

    clicked = Signal()

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setObjectName("AccentText")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("background: transparent;")

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


# ------------------------------- 空状态 -------------------------------


class EmptyState(QWidget):
    """空列表占位：一行居中弱化文字。

    旧版列表为空时是一片空白，用户分不清"没数据"还是"加载失败/卡住了"。
    """

    def __init__(self, text="暂无内容", parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, T.SP_M, 0, T.SP_M)
        self._label = make_label(text, "Tertiary", self)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setWordWrap(True)
        lay.addWidget(self._label)

    def set_text(self, text):
        self._label.setText(text)


# ------------------------------- 列表行 -------------------------------


class ListRow(QFrame):
    """自绘列表行：悬停圆角提亮、可选中、无网格线。

    子类通过覆写 `build_content(layout)` 往里放控件；也可以在构造后调 `add_widget`。
    选中/悬停用 **动态属性 + QSS**（`QFrame#ListRow[hovered="true"]`），
    改属性后 unpolish/polish 才会重新应用样式。
    """

    activated = Signal()
    context_requested = Signal(QPoint)

    def __init__(self, height=None, parent=None):
        super().__init__(parent)
        self.setObjectName("ListRow")
        self.setProperty("hovered", False)
        self.setProperty("selected", False)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setFixedHeight(int(height or T.ROW_H))
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._layout = QHBoxLayout(self)
        # 行内边距给到 SP_S：旧版 Treeview 行首没有任何内边距，圆点贴着左边缘。
        self._layout.setContentsMargins(T.SP_S, 0, T.SP_S, 0)
        self._layout.setSpacing(T.SP_S)

    def content_layout(self):
        return self._layout

    def add(self, widget, stretch=0):
        if widget is None:
            self._layout.addStretch(1)
        else:
            self._layout.addWidget(widget, stretch)
        return widget

    def _repolish(self):
        self.style().unpolish(self)
        self.style().polish(self)

    def set_selected(self, selected):
        if bool(self.property("selected")) == bool(selected):
            return
        self.setProperty("selected", bool(selected))
        self._repolish()

    def is_selected(self):
        return bool(self.property("selected"))

    def enterEvent(self, event):
        self.setProperty("hovered", True)
        self._repolish()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.setProperty("hovered", False)
        self._repolish()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.activated.emit()
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        self.context_requested.emit(event.globalPos())
        event.accept()


# ------------------------------- 可折叠分组 -------------------------------


class CollapsibleGroup(QWidget):
    """可折叠分组（KOOK 式：分组标题 + 折叠箭头 + 内容区）。

    用自绘标题行而非 QToolBox/QGroupBox：后两者的默认外观带边框与凹槽，
    与"无边框"的整体口径冲突，且样式覆盖成本比重写一个高。
    """

    def __init__(self, title="", collapsed=False, parent=None):
        super().__init__(parent)
        self._collapsed = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(T.SP_XS)

        self._header = QPushButton()
        self._header.setObjectName("Ghost")
        self._header.setCursor(Qt.CursorShape.PointingHandCursor)
        self._header.setFlat(True)
        self._header.clicked.connect(self.toggle)
        self._header.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        outer.addWidget(self._header)

        self._body = QWidget(self)
        self._body_layout = QVBoxLayout(self._body)
        # 内容区左侧留出箭头缩进，形成层级感
        self._body_layout.setContentsMargins(T.SP_S, 0, 0, 0)
        self._body_layout.setSpacing(2)
        outer.addWidget(self._body)

        self._title = title
        self._sync_header()
        if collapsed:
            self.set_collapsed(True)

    def _sync_header(self):
        arrow = "▸" if self._collapsed else "▾"
        self._header.setText("%s  %s" % (arrow, self._title))
        self._header.setStyleSheet("text-align: left; color: %s; font-size: %dpx; font-weight: 600;"
                                  % (T.FG_SECONDARY, T.FS_SMALL))

    def set_title(self, title):
        self._title = title
        self._sync_header()

    def toggle(self):
        self.set_collapsed(not self._collapsed)

    def set_collapsed(self, collapsed):
        self._collapsed = bool(collapsed)
        self._body.setVisible(not self._collapsed)
        self._sync_header()

    def is_collapsed(self):
        return self._collapsed

    def body_layout(self):
        return self._body_layout

    def add(self, widget):
        self._body_layout.addWidget(widget)
        return widget

    def clear(self):
        """清空内容区。逐个 deleteLater 而不是只 removeWidget：
        列表行每轮刷新都重建，不销毁会在长时间运行里累积成内存与事件泄漏
        （旧版 Treeview `delete(*get_children())` 就是在处理同一件事）。"""
        while self._body_layout.count():
            item = self._body_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()


# ------------------------------- 滚动容器 -------------------------------


class ScrollArea(QScrollArea):
    """纵向滚动容器：内部 widget 宽度跟随视口，滚动条按需显隐。

    三个必须处理的点（每个都对应一类真实缺陷）：

    1) **宽度跟随**：不设 `setWidgetResizable(True)` 时，内嵌 widget 宽度恒为它的
       sizeHint，窗口拉宽后内容仍挤在左边。
    2) **滚轮只在本容器内生效**：用 `bind_all` 式全局钩子（Tk 时代的做法）会劫持
       子列表（画面源列表）自己的滚动，表现为"滚列表却把整个面板滚了"。这里用
       `viewport().installEventFilter` 精确限定范围。
    3) **不溢出时隐藏滚动条**：始终显示会让界面两侧出现常驻竖条，与"干净"相反。
    """

    def __init__(self, parent=None, horizontal=False):
        super().__init__(parent)
        self.setWidgetResizable(True)
        # 无边框：QScrollArea 默认带 1px 凹槽边框，在深色主题下是一条灰线。
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("QScrollArea { background: transparent; }")
        self.viewport().setStyleSheet("background: transparent;")

        self._content = QWidget()
        self._content.setStyleSheet("background: transparent;")
        self._layout = QVBoxLayout(self._content)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(T.SP_S)
        self._layout.addStretch(1)
        self.setWidget(self._content)

        if horizontal:
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        else:
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self.viewport().installEventFilter(self)

    def body(self):
        """返回内容布局；新控件插在末尾的 stretch 之前。"""
        return self._layout

    def set_max_content_width(self, width):
        """限制内容列宽并左对齐，右侧留白。

        为什么需要：卡片铺满整屏时，窗口一宽右侧就是大片空白，而左侧标签与输入框
        被拉得很开——读起来像"未完成的表单"（截图验证过）。KOOK / OOPZ 这类平台的
        做法是内容列有上限。

        为什么**左对齐**而不是居中：居中会让不同页面的左缘随窗口宽度跳动，
        切换分页时视线要重新找起点；左对齐让起点恒定。

        实现用 `_content.setMaximumWidth`，并靠外层 `QHBoxLayout` 的末尾 stretch
        把内容压在左边。注意 `setWidgetResizable(True)` 下内容宽度默认跟随视口，
        只设 maximumWidth 时视口更宽则被压到上限——正是要的效果。
        """
        if not width or width <= 0:
            return
        self._content.setMaximumWidth(int(width))

    def add(self, widget):
        # insertWidget 到 count()-1：始终保持在末尾 stretch 之前，
        # 这样内容不足一屏时是"顶对齐"而不是"垂直居中漂浮"。
        self._layout.insertWidget(self._layout.count() - 1, widget)
        return widget

    def clear(self):
        while self._layout.count() > 1:
            item = self._layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def eventFilter(self, obj, event):
        # 滚轮只在指针位于本视口内时处理；否则交给子控件（子列表自己可滚）
        if obj is self.viewport() and event.type() == QEvent.Type.Wheel:
            bar = self.verticalScrollBar()
            if bar.maximum() <= bar.minimum():
                return False        # 无可滚内容：不要吞掉事件
        return super().eventFilter(obj, event)


# ------------------------------- 分隔线 -------------------------------


def make_divider(parent=None):
    """极低对比的分隔线。只在"确实需要切一刀"的地方用（如日志区与主区之间）。"""
    line = QFrame(parent)
    line.setObjectName("Divider")
    line.setFixedHeight(1)
    return line


# ------------------------------- 头像占位 -------------------------------


class InitialAvatar(QLabel):
    """首字母圆形色块（仓库没有头像资源，见 plan §6 D7）。

    颜色由名字哈希稳定挑选：同一个用户每次渲染颜色一致，不会"刷新一次换个颜色"。
    """

    _PALETTE = ("#4A5568", "#5A4A6E", "#3F5A5A", "#5A4A4A", "#4A5A3F", "#3F4A5A")

    def __init__(self, name="", size=28, parent=None):
        super().__init__(parent)
        self._size = int(size)
        self.setFixedSize(QSize(self._size, self._size))
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_name(name)

    def set_name(self, name):
        name = (name or "?").strip() or "?"
        idx = sum(ord(c) for c in name) % len(self._PALETTE)
        # 取首个非空字符；中文取首字，英文取首字母大写
        ch = name[0].upper()
        self.setText(ch)
        self.setStyleSheet(
            "background: %s; color: %s; border-radius: %dpx; font-size: %dpx; font-weight: 600;"
            % (self._PALETTE[idx], T.FG_PRIMARY, self._size // 2, max(10, self._size // 2 - 2))
        )
        self.setToolTip(name)


# ------------------------------- 提示气泡 -------------------------------


class Toast(QLabel):
    """轻量提示条（非模态）。

    v2.0 §P2 明确要求共享请求提示必须**非模态**：模态框会挡住悬浮窗背后的游戏
    画面，在游戏里点错就是一次挂机风险。这个控件就是那类提示的载体。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Pill")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setVisible(False)
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(0.96)
        self.setGraphicsEffect(self._effect)

    def show_message(self, text, msec=3200):
        self.setText(text)
        self.adjustSize()
        self.setVisible(True)
        self.raise_()
        # 用 QTimer.singleShot 而不是自建 QTimer 实例：单次定时器无需持有引用，
        # 也避免"面板关了但定时器还在改控件"的悬空访问。
        # 注意必须走 QTimer——PySide6 的 QObject **没有** singleShot 方法
        # （Qt 里那是 QTimer 的静态成员），写成 QObject.singleShot 会在
        # 第一次弹提示时抛 AttributeError，等于提示条完全不工作。
        QTimer.singleShot(int(msec), self._hide_if_same)

    def _hide_if_same(self):
        try:
            self.setVisible(False)
        except RuntimeError:
            # 控件已随面板销毁：这是正常时序（提示条生命周期短于主窗），不是错误。
            pass


def apply_theme_to(app):
    """便捷入口：应用主题。供两个入口模块在创建 QApplication 后调用一次。"""
    return theme.apply_theme(app)


def make_pixmap_placeholder(width, height, text=""):
    """生成占位图（用于预览区"暂无画面"）。

    Qt 下不能像 Tk 那样给 Label 设置空 image；这里给一个纯色 pixmap，
    保证控件尺寸稳定，不会因为文字长度变化导致面板宽度跳动。
    """
    pm = QPixmap(max(1, int(width)), max(1, int(height)))
    pm.fill(QColor(T.BG_INPUT))
    return pm
