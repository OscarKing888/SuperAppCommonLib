"""分区限制必须在真正执行的自然样条上成立，不能只检查控制点。"""
import numpy as np
import pytest

from app_common.photo_edit.model import AdjustmentStep, Recipe
from app_common.photo_edit.native import render_pixels
from app_common.photo_edit.tone_curve import ToneCurve, spline_samples


def render(points, samples=4096):
    pytest.importorskip("app_common.photo_edit._native")
    rgb = np.linspace(0, 1, samples, dtype=np.float32)
    data = np.full((1, samples, 4), .75, dtype=np.float32)
    data[..., :3] = rgb[:, None]
    step = AdjustmentStep("curves", {"master": [dict(input=x, output=y) for x, y in points]})
    output = render_pixels(data, Recipe(steps=[step]))
    assert np.all(output[..., 3] == .75)
    return output[0, :, 0]


@pytest.mark.parametrize("inputs", [(51, 128, 204), (18, 96, 185), (70, 159, 237), (70, 96, 237)])
def test_drag_limits_protect_entire_native_curve_and_follow_other_bands(inputs):
    curve = ToneCurve(inputs)
    for band, offset in [(0, 999), (1, -999), (2, 999), (0, -999), (1, 999), (2, -999)]:
        low, high = curve.bounds(band)
        assert low <= curve.offsets[band] <= high
        before = curve
        curve = curve.adjust(band, offset)
        assert curve.offsets[band] == (high if offset > 0 else low)
        assert curve.bounds(band) == (low, high)
        assert all(curve.points[i+1] == before.points[i+1] for i in range(3) if i != band)
        assert ToneCurve.from_points(curve.points) == curve
        actual = render(curve.points)
        assert actual[0] == 0 and actual[-1] == 1
        # 4096 项浮点查表的相邻采样不反转、不出现平坦裁切段。
        slopes = np.diff(actual) * (len(actual) - 1)
        assert slopes.min() > .198 and slopes.max() < 4.502
        codes = np.rint(render(curve.points, 256) * 255)
        assert codes[1] > 0 and codes[-2] < 255
    assert curve.bounds(1) != ToneCurve(inputs).bounds(1)


def test_regular_and_overshooting_free_curves_match_the_native_graph():
    # 自由点模式有意允许创作性反转，图和渲染都应显示实际越界后的平顶。
    for points in ([(.12, .25), (.23, .8), (.58, .73), (.9, .13)],
                   [(0., 0.), (.3, .98), (.6, .99), (1., 1.)],
                   ToneCurve().adjust(1, 34).points):
        samples = [y for _, y in spline_samples(points, 4095)]
        np.testing.assert_allclose(samples, render(points), atol=1e-6)


def test_camera_graph_and_range_boundaries_match_native_point_curve():
    pytest.importorskip("app_common.photo_edit._native")
    # Camera RAW 使用 1024 项单调三次查找表，和调色的自然样条不同。
    ramp = np.linspace(0, 1, 1024, dtype=np.float32)
    data = np.ones((1, len(ramp), 4), dtype=np.float32)
    data[..., :3] = ramp[:, None]
    tone = ToneCurve().adjust(0, 12).adjust(2, -15)
    curves = [tone.adjust(band, limit).points for band in range(3) for limit in tone.bounds(band)]
    curves += [[(.1, .2), (.3, .7), (.6, .7), (.82, .68), (.95, .9)],
               [(.1, .1), (.85, .85)]]
    for points in curves:
        recipe = Recipe()
        recipe.camera["pointCurve"] = [[x * 255, y * 255] for x, y in points]
        actual = render_pixels(data, recipe)
        samples = [y for _, y in spline_samples(points, len(ramp) - 1, camera_raw=True)]
        np.testing.assert_allclose(samples, actual[0, :, 0], atol=1e-6)


def test_only_losslessly_representable_points_switch_to_protected_controls():
    assert ToneCurve.from_points([]) == ToneCurve.from_points([[0., 0.], [1., 1.]]) == ToneCurve()
    assert ToneCurve.from_points([[0., 0.], [.5, .68], [1., 1.]]) is None
    assert ToneCurve.from_points(ToneCurve(offsets=(0, 0, 50)).points) is None
    points = ToneCurve().points
    points[1] = (.2, .200001)
    assert ToneCurve.from_points(points) is None
