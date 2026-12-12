# -*- coding: utf-8 -*-
"""两款应用共用的设置页导航：左侧 Tab、横排文字及图标。"""

try:
    from PyQt6.QtCore import QRect, QSize, Qt
    from PyQt6.QtGui import QIcon, QPainter, QPalette, QPen
    from PyQt6.QtWidgets import QApplication, QTabBar, QTabWidget, QStyle, QStyleFactory, QStyleOptionTab, QToolButton
except ImportError:  # pragma: no cover - PyQt5 fallback
    from PyQt5.QtCore import QRect, QSize, Qt
    from PyQt5.QtGui import QIcon, QPainter, QPalette, QPen
    from PyQt5.QtWidgets import QApplication, QTabBar, QTabWidget, QStyle, QStyleFactory, QStyleOptionTab, QToolButton


class SidebarTabBar(QTabBar):
    """原生 Tab 交互配合统一横排绘制，避免 macOS 竖向样式旋转内容。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setExpanding(False)
        self.setMouseTracking(True)
        # Qt 把 scroller 的宽度平分给两个纵向箭头，空间不足时按钮会互相遮挡。
        self.setUsesScrollButtons(True)
        self.setStyleSheet("QTabBar::scroller { width: 48px; }")
        # macOS 原生样式不绘制竖向滚动箭头，仅给这两个原生按钮使用 Fusion。
        scroll_style = QStyleFactory.create("Fusion")
        if scroll_style is not None:
            scroll_style.setParent(self)
            for button in self.findChildren(QToolButton):
                button.setStyle(scroll_style)

    def tabSizeHint(self, index):
        icon_width = self.iconSize().width() + 8 if not self.tabIcon(index).isNull() else 0
        return QSize(max(132, self.fontMetrics().horizontalAdvance(self.tabText(index)) + icon_width + 30),
                     max(40, self.fontMetrics().height() + 20, self.iconSize().height() + 16))

    def minimumTabSizeHint(self, index):
        return self.tabSizeHint(index)

    def keyPressEvent(self, event):
        # 原生 QTabBar 竖排时仍只响应左右键，补上与页面排列方向一致的上下键。
        keys = getattr(Qt, "Key", Qt)
        if (event.key() in (keys.Key_Up, keys.Key_Down)
                and event.modifiers() == getattr(Qt, "KeyboardModifier", Qt).NoModifier):
            step = 1 if event.key() == keys.Key_Down else -1
            index = self.currentIndex() + step
            while 0 <= index < self.count():
                if self.isTabVisible(index) and self.isTabEnabled(index):
                    self.setCurrentIndex(index)
                    break
                index += step
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setFont(self.font())
        states = getattr(QStyle, "StateFlag", QStyle)
        roles = getattr(QPalette, "ColorRole", QPalette)
        groups = getattr(QPalette, "ColorGroup", QPalette)
        modes = getattr(QIcon, "Mode", QIcon)
        icon_states = getattr(QIcon, "State", QIcon)
        alignment = getattr(Qt, "AlignmentFlag", Qt)
        try:
            for index in range(self.count()):
                if not self.isTabVisible(index):
                    continue
                option = QStyleOptionTab()
                self.initStyleOption(option, index)
                selected = index == self.currentIndex()
                enabled = bool(option.state & states.State_Enabled)
                group = groups.Active if enabled else groups.Disabled
                palette = option.palette
                rect = self.tabRect(index)
                background = roles.Highlight if selected else (
                    roles.Button if option.state & states.State_MouseOver else roles.Window)
                foreground = roles.HighlightedText if selected else roles.WindowText
                # 背景、图标、文字都使用 tabRect；不调用会旋转/重排内容的原生 Tab 绘制。
                painter.setPen(getattr(Qt, "PenStyle", Qt).NoPen)
                painter.setBrush(palette.color(group, background))
                painter.drawRoundedRect(rect.adjusted(3, 3, -3, -3), 6, 6)
                content = rect.adjusted(14, 4, -14, -4)
                if not option.icon.isNull():
                    size = self.iconSize()
                    icon_rect = QRect(content.left(), rect.center().y() - size.height() // 2,
                                      size.width(), size.height())
                    mode = modes.Disabled if not enabled else modes.Selected if selected else modes.Normal
                    option.icon.paint(painter, icon_rect, alignment.AlignCenter, mode,
                                      icon_states.On if selected else icon_states.Off)
                    content.setLeft(icon_rect.right() + 9)
                painter.setPen(palette.color(group, foreground))
                text = self.fontMetrics().elidedText(self.tabText(index),
                    getattr(Qt, "TextElideMode", Qt).ElideRight, max(0, content.width()))
                painter.drawText(content, alignment.AlignLeft | alignment.AlignVCenter, text)
                if selected and self.hasFocus():
                    painter.setBrush(getattr(Qt, "BrushStyle", Qt).NoBrush)
                    painter.setPen(QPen(palette.color(group, foreground), 1,
                                        getattr(Qt, "PenStyle", Qt).DotLine))
                    painter.drawRoundedRect(rect.adjusted(6, 6, -6, -6), 4, 4)
        finally:
            painter.end()


class SidebarTabWidget(QTabWidget):
    """使用原生 addTab / setCurrentWidget 扩展页面，保留键盘和主题行为。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SettingsSidebarTabs")
        # West 方向的 left 表示从顶部开始排列，覆盖 macOS 默认的居中对齐。
        self.setStyleSheet("QTabWidget#SettingsSidebarTabs::tab-bar { alignment: left; }")
        self.setTabBar(SidebarTabBar(self))
        self.setTabPosition(getattr(QTabWidget, "TabPosition", QTabWidget).West)
        self.setIconSize(QSize(20, 20))
        QApplication.instance().paletteChanged.connect(self._on_application_palette_changed)

    def _on_application_palette_changed(self, palette):
        # 局部样式表会缓存导航和页面的调色板，换肤时原地更新，保留页面和输入。
        self.setStyleSheet(self.styleSheet())
