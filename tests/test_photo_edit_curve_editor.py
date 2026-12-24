"""分区图、滑块和键盘应当共用真实的可调边界。"""

import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication

from app_common.photo_edit.qt_controls import HistogramView, ToneCurveEditor
from app_common.photo_edit.tone_curve import ToneCurve

_APP = QApplication.instance() or QApplication([])


@pytest.mark.parametrize("camera_raw", [False, True])
def test_rgb_background_shares_peak_aligns_with_input_and_clears(camera_raw):
    editor = ToneCurveEditor(camera_raw=camera_raw)
    graph = editor.graph
    graph.resize(340, 210)
    stats = HistogramView()
    stats.paths_changed.connect(graph.set_histogram_paths)
    changes = QSignalSpy(editor.changed)
    original = graph.grab().toImage()
    channels = [[0] * 256 for _ in range(3)]
    # 绿通道是另外两通道一半高、两倍宽，三个通道的样本数相同。
    for channel, center, width in zip(channels, (46, 147, 222), (8, 16, 8)):
        channel[center-width: center+width] = [16 // width] * (2 * width)
    histogram = dict(channels=channels, samples=32, shadows=0, highlights=0)
    stats.set_histogram(histogram)
    assert graph.histogram_paths is stats.histogram_paths
    painted = graph.grab().toImage()

    def pixel(image, x, y):
        pos = graph._point((x / 255, y)) * image.devicePixelRatio()
        return image.pixelColor(pos.toPoint()).getRgb()[:3]

    for channel, x in enumerate((46, 147, 222)):
        rgb = pixel(painted, x, .35)
        assert rgb[channel] > max(rgb[:channel] + rgb[channel+1:])
        assert rgb != pixel(original, x, .35)
    assert pixel(painted, 147, .68) == pixel(original, 147, .68)
    assert pixel(painted, 46, .68) != pixel(original, 46, .68)
    assert pixel(painted, 222, .68) != pixel(original, 222, .68)
    # 更新背景不影响实线、当前分区控制点及控件事件。
    assert pixel(painted, 128, 128 / 255) == pixel(original, 128, 128 / 255)
    stats.set_histogram(None)
    assert not graph.histogram_paths and graph.grab().toImage() == original
    stats.set_histogram(histogram)
    editor.set_points([], master=False)
    assert graph.histogram_paths is stats.histogram_paths
    assert pixel(graph.grab().toImage(), 46, .35) == pixel(painted, 46, .35)
    stats.set_histogram(dict(channels=[[0]*256]*3, samples=0, shadows=0, highlights=0))
    assert not graph.histogram_paths and not changes
    editor.deleteLater()
    stats.deleteLater()


@pytest.mark.parametrize("camera_raw", [False, True])
def test_range_paints_between_limits_and_stays_on_pressed_band(camera_raw, monkeypatch):
    editor = ToneCurveEditor(camera_raw=camera_raw)
    editor.resize(360, 510)
    editor.show()
    _APP.processEvents()
    try:
        graph = editor.graph
        changes = QSignalSpy(editor.changed)
        start = graph._point(graph.points[1]).toPoint()
        # 离屏平台的全局光标可能仍在先前测试的窗口上，直接给图发送无按键悬停事件。
        hover = QMouseEvent(QEvent.Type.MouseMove, QPointF(start), QPointF(graph.mapToGlobal(start)),
                            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        _APP.sendEvent(graph, hover)
        assert graph.preview_band == 0 and graph.selected == 2
        assert not changes
        QTest.mousePress(graph, Qt.MouseButton.LeftButton, pos=start)
        end = QPoint(graph._point(graph.points[3]).toPoint().x(), 1)
        QTest.mouseMove(graph, end)
        assert graph.preview_band == 0 and graph.selected == 1
        low, high = ToneCurve().bounds(0)
        assert editor.band_editors[0].value() == graph.tone.offsets[0] == high
        assert graph.tone.offsets[1:] == (0, 0)

        # 对比实际绘制像素，排除背景分区和网格。控制点处范围内有填色，范围外不应涂色。
        shaded = graph.grab().toImage()
        with monkeypatch.context() as patch:
            patch.setattr(graph, "_draw_range", lambda *_: None)
            plain = graph.grab().toImage()
        def pixel(offset):
            x = graph.tone.inputs[0]
            point = graph._point((x / 255, (x + offset) / 255))
            return (point * shaded.devicePixelRatio()).toPoint()
        for offset in (low + 6, high - 14):
            assert shaded.pixel(pixel(offset)) != plain.pixel(pixel(offset))
        for offset in (low - 6, high + 14):
            assert shaded.pixel(pixel(offset)) == plain.pixel(pixel(offset))
        QTest.mouseRelease(graph, Qt.MouseButton.LeftButton, pos=end)
        assert [commit for _, commit in changes] == [False, True]
        QTest.keyClick(graph, Qt.Key.Key_Right)
        assert graph.preview_band == 1
        assert graph.tone.bounds(1) != ToneCurve().bounds(1)
        middle = editor.band_editors[1]
        assert (middle.spin.minimum(), middle.spin.maximum()) == graph.tone.bounds(1)
        middle.spin.setValue(-999)
        assert middle.value() == graph.tone.bounds(1)[0]
    finally:
        editor.close()
        editor.deleteLater()


def test_curve_restoration_and_mode_switches_are_silent():
    editor = ToneCurveEditor()
    changes = QSignalSpy(editor.changed)
    tone = ToneCurve((40, 118, 206), (7, 1, -6))
    editor.set_points(tone.points)
    assert editor.graph.tone == tone
    assert tuple(control.value() for control in editor.band_editors) == tone.offsets
    editor.protection.click()
    assert editor.graph.preview_band is None
    editor.protection.click()
    editor.set_points(tone.points, master=False)
    assert editor.graph.preview_band is None and editor.protection.isHidden()
    custom = [(0., 0.), (.4, .51), (1., 1.)]
    editor.set_points(custom)
    assert editor.graph.preview_band is None and editor.protection.isHidden()
    assert list(map(tuple, editor.graph.points)) == custom
    assert not changes
    editor.reset_button.click()
    assert editor.graph.tone == ToneCurve() and list(changes) == [[[], True]]
    editor.deleteLater()


@pytest.mark.parametrize("initial", [[], [(0, 0), (1, 1)], ToneCurve().points])
def test_return_to_neutral_keeps_original_points(initial):
    editor = ToneCurveEditor()
    editor.set_points(initial)
    changes = QSignalSpy(editor.changed)
    slider = editor.band_editors[2].slider
    slider.setSliderDown(True)
    slider.setSliderDown(False)
    assert not changes and editor.graph.preview_band == 2
    slider.setSliderDown(True)
    slider.setValue(-10)
    slider.setValue(0)
    slider.setSliderDown(False)
    assert changes[-1] == [initial, True]
    editor.deleteLater()
