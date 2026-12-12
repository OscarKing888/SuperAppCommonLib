"""调色页的分区曲线。配方仍只存 RGB 点，预览与导出继续使用原生曲线。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache

# 用面板的 0–255 灰阶表示位置和偏移，实际渲染仍为浮点数。
BAND_NAMES = ("暗部", "中灰", "高光")
BAND_LIMITS = ((18, 70), (96, 159), (185, 237))
_MAX_OFFSET = 64


def _segments(points):
    """与 compose/src/adjust.rs 的 curve_lut 一致，求自然三次样条各段系数。"""
    # 原生渲染会合并重合点。旧自由曲线可能含有非常靠近的两个点。
    knots = []
    for x, y in points:
        if not knots or x - knots[-1][0] >= 1e-6:
            knots.append((x, y))
    if len(knots) < 2:
        knots = [(0., 0.), (1., 1.)]
    widths = [b[0] - a[0] for a, b in zip(knots, knots[1:])]
    slopes = [(b[1] - a[1]) / w for a, b, w in zip(knots, knots[1:], widths)]
    # 两端二阶导数为零，消元求解内部节点的二阶导数。
    upper = [0.] * len(knots)
    second = [0.] * len(knots)
    for i in range(1, len(knots) - 1):
        left, right = widths[i - 1], widths[i]
        diag = 2 * (left + right) - left * upper[i - 1]
        upper[i] = right / diag
        second[i] = (6 * (slopes[i] - slopes[i - 1]) - left * second[i - 1]) / diag
    for i in range(len(knots) - 2, 0, -1):
        second[i] -= upper[i] * second[i + 1]
    for i, width in enumerate(widths):
        x, y = knots[i]
        # t = 输入 - x，输出 = y + b*t + c*t² + d*t³。
        b = slopes[i] - width * (2 * second[i] + second[i + 1]) / 6
        yield x, y, width, b, second[i] / 2, (second[i + 1] - second[i]) / (6 * width)


def spline_samples(points, count):
    """按图的逻辑像素宽度采样，首尾点外为常数，和原生曲线一样限制输出。"""
    segments = list(_segments(points))
    index = 0
    for i in range(count + 1):
        value = i / count
        while index + 1 < len(segments) and value > segments[index + 1][0]:
            index += 1
        x, y, w, b, c, d = segments[index]
        t = min(w, max(0., value - x))
        yield value, min(1., max(0., y + t * (b + t * (c + t * d))))


def _safe(points):
    # 只约束控制点顺序仍可能在点间回折。逐段检查导数二次式的端点和内部极值，
    # 限制最小局部反差和最大噪声增益。首尾再为 8 位舍入保留一档灰阶。
    for x, _, w, b, c, d in _segments(points):
        slopes = [b, b + w * (2 * c + 3 * d * w)]
        if (x == 0 and b < .55) or (x + w == 1 and slopes[1] < .55):
            return False
        if d and 0 < -c / (3 * d) < w:
            slopes.append(b - c * c / (3 * d))
        if min(slopes) < .2 or max(slopes) > 4.5:
            return False
    return True


@dataclass(frozen=True)
class ToneCurve:
    """三段的输入位置和相对原始对角线的偏移，共用一条首尾固定的曲线。"""

    inputs: tuple[int, int, int] = (51, 128, 204)
    offsets: tuple[int, int, int] = (0, 0, 0)

    @property
    def points(self):
        middle = [(x / 255, (x + delta) / 255) for x, delta in zip(self.inputs, self.offsets)]
        return [(0., 0.), *middle, (1., 1.)]

    @classmethod
    def from_points(cls, points):
        """只接管可无损表示的总曲线。旧配方和自由点不做隐式拟合。"""
        points = list(map(tuple, points))
        if not points or points == [(0, 0), (1, 1)]:
            return cls()
        if len(points) != 5:
            return None
        inputs = tuple(round(x * 255) for x, _ in points[1:-1])
        offsets = tuple(round((y - x) * 255) for x, y in points[1:-1])
        curve = cls(inputs, offsets)
        if (not all(lo <= x <= hi for x, (lo, hi) in zip(inputs, BAND_LIMITS))
                or max(map(abs, offsets)) > _MAX_OFFSET
                or points != curve.points or not _safe(points)):
            return None
        return curve

    @classmethod
    def fit(cls, inputs, offsets):
        """自动估计越界时把三个偏移等比例缩回，保持整条曲线的意图。"""
        inputs = tuple(max(lo, min(hi, round(x * 255))) for x, (lo, hi) in zip(inputs, BAND_LIMITS))
        peak = max(_MAX_OFFSET, *(abs(round(v * 255)) for v in offsets))
        for gain in range(_MAX_OFFSET, 0, -1):
            curve = cls(inputs, tuple(round(v * 255 * gain / peak) for v in offsets))
            if _safe(curve.points):
                return curve
        return cls(inputs)

    def _replace(self, band, offset):
        values = list(self.offsets)
        values[band] = offset
        return replace(self, offsets=tuple(values))

    @lru_cache(maxsize=128)
    def bounds(self, band):
        # 固定横坐标和另两点时，每一处斜率都是本点偏移的线性函数，
        # 所有不等式的交集仍是区间。由当前安全值向两侧二分求整数边界。
        def limit(direction):
            valid, invalid = self.offsets[band], direction * (_MAX_OFFSET + 1)
            while abs(invalid - valid) > 1:
                mid = (valid + invalid) // 2
                if _safe(self._replace(band, mid).points):
                    valid = mid
                else:
                    invalid = mid
            return valid
        return limit(-1), limit(1)

    def adjust(self, band, offset):
        low, high = self.bounds(band)
        return self._replace(band, max(low, min(high, round(offset))))
