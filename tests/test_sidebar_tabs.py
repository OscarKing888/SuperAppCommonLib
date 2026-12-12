"""原生 macOS 等样式下，侧边 Tab 的背景、图标和文字必须落在同一横向按钮中。"""
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QIcon, QImage, QPalette, QPixmap
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QStyleFactory, QToolButton, QWidget

from app_common.sidebar_tabs import SidebarTabWidget

_APP = QApplication.instance() or QApplication([])


@pytest.mark.parametrize('style', QStyleFactory.keys())
@pytest.mark.parametrize('dark', [False, True])
@pytest.mark.parametrize('scale', [1, 2])
def test_native_style_renders_horizontal_selected_tab_and_switches_pages(style, dark, scale):
    old_style, old_palette = _APP.style().objectName(), _APP.palette()
    _APP.setStyle(style)
    palette = QPalette(old_palette)
    for role, color in ((QPalette.ColorRole.Window, '#303030' if dark else '#eeeeee'),
                        (QPalette.ColorRole.WindowText, '#eeeeee' if dark else '#222222'),
                        (QPalette.ColorRole.Highlight, '#0078df'),
                        (QPalette.ColorRole.HighlightedText, '#ffffff')):
        palette.setColor(role, QColor(color))
    _APP.setPalette(palette)
    tabs = SidebarTabWidget()
    pixmap = QPixmap(20, 20)
    pixmap.fill(QColor('#e8b550'))
    first, second = QWidget(), QWidget()
    icon = QIcon(pixmap)
    icon.addPixmap(pixmap, QIcon.Mode.Selected, QIcon.State.On)
    tabs.addTab(first, icon, '安全区')
    tabs.resize(440, 260)
    tabs.show()
    _APP.processEvents()
    try:
        bar = tabs.tabBar()
        # 必须检查栏在整个窗口中的位置；只截取 tabBar 会漏掉 macOS 垂直居中。
        assert bar.y() <= 4
        tabs.resize(440, 660)
        _APP.processEvents()
        assert bar.y() <= 4
        rect = bar.tabRect(0)
        rendered = QImage(bar.width()*scale, bar.height()*scale, QImage.Format.Format_ARGB32)
        rendered.setDevicePixelRatio(scale)
        rendered.fill(Qt.GlobalColor.transparent)
        bar.render(rendered)
        # 蓝色选中背景横跨按钮；原生 macOS 旧实现把背景转成竖条或不绘制文字。
        for x in (rect.left()+10, rect.right()-10):
            assert rendered.pixelColor(x*scale, (rect.center().y()-10)*scale).name() == '#0078df'
        assert any(rendered.pixelColor(x, y).name() == '#ffffff'
                   for x in range(44*scale, (rect.right()-10)*scale)
                   for y in range(10*scale, (rect.bottom()-8)*scale))
        assert any(rendered.pixelColor(x, y).name() == '#e8b550'
                   for x in range(14*scale, 34*scale)
                   for y in range(10*scale, 30*scale))
        tabs.addTab(second, '其他设置')
        _APP.processEvents()
        assert bar.y() <= 4
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(1).center())
        assert tabs.currentWidget() is second
        bar.setFocus()
        QTest.keyClick(bar, Qt.Key.Key_Left)
        assert tabs.currentWidget() is first
        tabs.setTabEnabled(1, False)
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(1).center())
        assert tabs.currentWidget() is first
    finally:
        tabs.close()
        tabs.deleteLater()
        _APP.processEvents()
        _APP.setStyle(old_style)
        _APP.setPalette(old_palette)


@pytest.mark.parametrize('style', QStyleFactory.keys())
def test_overflow_arrows_have_separate_click_targets_and_reach_both_ends(style):
    previous = _APP.style().objectName()
    _APP.setStyle(style)
    tabs = SidebarTabWidget()
    try:
        font = tabs.font()
        font.setPixelSize(22)
        tabs.setFont(font)
        for i in range(10):
            tabs.addTab(QWidget(), f'保护等级徽章{i}')
        tabs.resize(460, 260)
        tabs.show()
        _APP.processEvents()
        bar = tabs.tabBar()
        up, down = sorted((w for w in bar.findChildren(QToolButton) if w.isVisible()), key=lambda w: w.y())
        # Qt 将两个原生按钮的边框共用一个像素，箭头和可点击的内部不能重叠。
        assert up.geometry().bottom() <= down.geometry().top()
        for button, target in ((down, tabs.count() - 1), (up, 0)):
            for _ in range(tabs.count()):
                if not button.isEnabled():
                    break
                assert bar.childAt(button.geometry().center()) is button
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                _APP.processEvents()
            rect = bar.tabRect(target)
            assert 0 <= rect.top() and rect.bottom() < up.y()
            QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=rect.center())
            assert tabs.currentIndex() == target
        tabs.setTabEnabled(1, False)
        tabs.setTabVisible(2, False)
        bar.setFocus()
        QTest.keyClick(bar, Qt.Key.Key_Down)
        assert tabs.currentIndex() == 3
        QTest.keyClick(bar, Qt.Key.Key_Up)
        assert tabs.currentIndex() == 0
    finally:
        tabs.close()
        tabs.deleteLater()
        _APP.setStyle(previous)


def test_live_palette_change_updates_navigation_and_open_page():
    old_palette = _APP.palette()
    tabs = SidebarTabWidget()
    tabs.addTab(QWidget(), '设置')
    page = QWidget()
    tabs.addTab(page, '编辑')
    tabs.setCurrentWidget(page)
    tabs.show()
    _APP.processEvents()
    try:
        palette = QPalette(old_palette)
        palette.setColor(QPalette.ColorRole.WindowText, QColor('#467294'))
        palette.setColor(QPalette.ColorRole.Highlight, QColor('#a7451e'))
        _APP.setPalette(palette)
        _APP.processEvents()
        assert tabs.tabBar().palette().highlight() == palette.highlight()
        assert page.palette().windowText() == palette.windowText()
        assert tabs.currentWidget() is page
    finally:
        tabs.close()
        tabs.deleteLater()
        _APP.setPalette(old_palette)
