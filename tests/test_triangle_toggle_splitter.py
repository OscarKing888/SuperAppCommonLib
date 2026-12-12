"""折叠分栏只影响目标和相邻可见栏，恢复工作区后也一样。"""
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel

from app_common.triangle_toggle_splitter import TriangleToggleSplitter

_APP = QApplication.instance() or QApplication([])


@pytest.fixture(params=[Qt.Orientation.Horizontal, Qt.Orientation.Vertical])
def splitter(request):
    panes = TriangleToggleSplitter(request.param)
    for i in range(4):
        panes.addWidget(QLabel(str(i)))
    panes.set_handle_toggle_target(3, 3)
    panes.resize(800, 800)
    panes.show()
    panes.setSizes([125, 200, 280, 180])
    _APP.processEvents()
    yield panes
    panes.close()
    panes.deleteLater()


def test_independent_edges_and_resize_survive_out_of_order_restore(splitter):
    def click(index):
        handle = splitter.handle(index)
        QTest.mouseClick(handle, Qt.MouseButton.LeftButton, pos=handle.rect().center())
        _APP.processEvents()

    original = splitter.sizes()
    click(1)
    click(3)
    assert splitter.sizes()[0] == splitter.sizes()[-1] == 0
    saved = splitter.export_panel_state()
    splitter.setSizes(original)
    assert splitter.restore_panel_state(saved)
    click(1)
    assert splitter.sizes() == [125, 200, 460, 0]
    splitter.setSizes([140, 185, 460, 0])
    click(3)
    assert splitter.sizes() == [140, 185, 280, 180]


def test_collapsing_next_to_an_already_hidden_pane_does_not_reopen_it(splitter):
    splitter.toggle_panel_for_handle(splitter.handle(2))
    splitter.toggle_panel_for_handle(splitter.handle(1))
    assert splitter.sizes() == [0, 0, 605, 180]
    splitter.toggle_panel_for_handle(splitter.handle(1))
    assert splitter.sizes() == [125, 0, 480, 180]


def test_adjacent_panes_return_to_original_sizes_in_either_order(splitter):
    original = splitter.sizes()
    for order in ((1, 2), (2, 1)):
        for index in (*order, *order):
            splitter.toggle_panel_for_handle(splitter.handle(index))
        assert splitter.sizes() == original


def test_restore_after_shrinking_neighbour_does_not_resize_unrelated_panes(splitter):
    splitter.toggle_panel_for_handle(splitter.handle(3))
    splitter.setSizes([180, 475, 130, 0])
    splitter.toggle_panel_for_handle(splitter.handle(3))
    sizes = splitter.sizes()
    assert sizes[:2] == [180, 475]
    assert sizes[2] + sizes[3] == 130 and min(sizes[2:]) > 1


def test_arrow_contrast_and_tooltips_match_orientation(splitter):
    vertical = splitter.orientation() == Qt.Orientation.Vertical
    first, last = splitter.handle(1), splitter.handle(3)
    assert first.toolTip() == ('折叠上方面板' if vertical else '折叠左侧面板')
    assert last.toolTip() == ('折叠下方面板' if vertical else '折叠右侧面板')
    for background, text in (('#f5f5f5', '#202124'), ('#282828', '#dcdcdc')):
        palette = QPalette()
        palette.setColor(QPalette.ColorRole.Window, QColor(background))
        palette.setColor(QPalette.ColorRole.WindowText, QColor(text))
        splitter.setPalette(palette)
        image = first.grab().toImage()
        center = image.pixelColor(image.width() // 2, image.height() // 2)
        assert abs(center.lightness() - QColor(background).lightness()) > 80
