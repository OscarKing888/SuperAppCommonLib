"""Estimate ordinary color-editor parameters from bounded previews; no Qt or writes."""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

from app_common.image_processing_types import check_cancelled
from .catalog import ADJUSTMENT_TITLES, adjustment_defaults
from .model import AdjustmentStep, Recipe
from .tone_curve import ToneCurve, spline_samples

AUTO_MODES = {"all": "一键自动调节", "tone": "自动色调", "contrast": "自动对比度", "color": "自动颜色"}
AUTO_BASIC_KINDS = ("brightnessContrast", "levels", "curves", "exposure", "vibrance", "colorBalance")
_PREFIX = "auto-levels-"
_BASIC_PREFIX = "auto-basic-"
_MAX_SAMPLES = 262144


def auto_step_mode(step):
    if step.kind in AUTO_BASIC_KINDS and step.id.startswith(_BASIC_PREFIX):
        return "all"
    if step.kind == "levels" and step.id.startswith(_PREFIX):
        mode = step.id[len(_PREFIX):].split("-", 1)[0]
        if mode in AUTO_MODES:
            return mode
    return None


def _replaceable_step(recipe):
    return bool(recipe.steps and recipe.steps[-1].enabled
                and auto_step_mode(recipe.steps[-1]) in {"tone", "contrast", "color"})


def can_auto_adjust(recipe, mode="all"):
    if mode == "all":
        missing = set(AUTO_BASIC_KINDS) - {step.kind for step in recipe.steps}
        return len(recipe.steps) + len(missing) <= 64
    return len(recipe.steps) < 64 or _replaceable_step(recipe)


def _endpoints(low, high):
    # 最多放大四倍反差，避免雾天／暗部噪声被窄直方图过度拉伸。
    if high - low < .25:
        low = max(0., min(float((low + high) / 2) - .125, .75))
        high = low + .25
    return round(float(low), 6), round(float(high), 6)


def _sample_rgb(rgba):
    array = np.asarray(rgba)
    if array.ndim != 3 or array.shape[2] != 4:
        raise ValueError("自动调节需要 RGBA 像素")
    stride = max(1, math.ceil(math.sqrt(array.shape[0] * array.shape[1] / _MAX_SAMPLES)))
    column_stride = max(1, math.ceil(array.shape[1] * math.ceil(array.shape[0] / stride) / _MAX_SAMPLES))
    sampled = array[::stride, ::column_stride]
    valid = np.isfinite(sampled).all(axis=2) & (sampled[..., 3] >= .5)
    return np.clip(sampled[..., :3][valid], 0, 1).astype(np.float64)


def auto_levels(rgba, mode="tone"):
    """Legacy single-purpose levels estimators, retained for saved CLI workflows."""
    if mode not in {"tone", "contrast", "color"}:
        raise ValueError("未知自动调节模式")
    params = adjustment_defaults("levels")
    rgb = _sample_rgb(rgba)
    if len(rgb) < 32:
        return params
    low, high = np.percentile(rgb, [.5, 99.5], axis=0)
    spans = high - low
    if float(spans.max()) < .03:
        return params
    if mode == "contrast":
        black, white = _endpoints(low.min(), high.max())
        params["master"].update(in_black=black, in_white=white)
        return params
    corrected = rgb.copy()
    for i, channel in enumerate(params["per_channel"]):
        if spans[i] < .03:
            continue
        black, white = _endpoints(low[i], high[i])
        channel.update(in_black=black, in_white=white)
        corrected[:, i] = np.clip((rgb[:, i] - black) / (white - black), 0, 1)
    if mode == "color":
        luminance = corrected @ np.array([.2126, .7152, .0722])
        neutral = ((np.ptp(corrected, axis=1) <= .25 * np.maximum(corrected.max(axis=1), .01))
                   & (luminance > .1) & (luminance < .9))
        # 只用近中性色，不能把整片绿叶／晚霞的平均色强行变灰。
        if neutral.sum() >= max(32, math.ceil(len(rgb) * .01)):
            middle = np.median(corrected[neutral], axis=0)
            target = float(middle @ np.array([.2126, .7152, .0722]))
            for i, channel in enumerate(params["per_channel"]):
                if spans[i] >= .03:
                    channel["gamma"] = round(float(np.clip(math.log(middle[i]) / math.log(target), .8, 1.25)), 4)
    return params


@dataclass
class AutoAdjustmentResult:
    recipe: Recipe
    mode: str
    changed: bool
    step_ids: tuple[str, ...] = ()


def prepare_auto_adjustment(state, mode="all", *, cache=None, cancelled=None, developed=None):
    """Analyze the current input and edits in a worker, without mutating state.

    Default to integrated basic-group correction. Explicit legacy modes retain
    their trailing-levels replacement behavior for existing scripts.
    """
    from .pipeline import render_recipe
    from .storage import PhotoEditState

    if mode not in AUTO_MODES:
        raise ValueError("未知自动调节模式")
    if mode == "all":
        return _prepare_all_adjustments(state, cache=cache, cancelled=cancelled, developed=developed)
    check_cancelled(cancelled)
    snapshot = PhotoEditState.from_dict(state.source, state.to_dict())
    original = snapshot.current.recipe.validated()
    if not can_auto_adjust(original, mode):
        raise ValueError("最多支持 64 个步骤，请移除一个步骤后再自动调节。")
    recipe = snapshot.current.recipe
    previous = recipe.steps.pop() if _replaceable_step(recipe) else None
    preview = render_recipe(snapshot, proxy=True, cache=cache, cancelled=cancelled,
                            developed=developed, histogram=False)
    check_cancelled(cancelled)
    params = auto_levels(preview.rgba, mode)
    check_cancelled(cancelled)
    if params != adjustment_defaults("levels"):
        step = AdjustmentStep("levels", params)
        step.id = (previous.id if previous and auto_step_mode(previous) == mode
                   else _PREFIX + mode + "-" + step.id)
        recipe.steps.append(step)
    recipe = recipe.validated()
    return AutoAdjustmentResult(recipe, mode, recipe != original)


def _is_backlit(luma):
    if len(luma) < 32:
        return False
    p1, p10, middle, p90 = np.percentile(luma, [1, 10, 50, 90])
    # 大面积亮背景与暗主体并存时，中位数代表天空，不能据此全局压暗。
    # 同时要求明显暗部和稀疏中间调，避免把一般偏亮照片当成逆光场景。
    if middle > .65 and p10 < .25 and p90 > .8 and np.mean((luma >= .3) & (luma <= .65)) < .15:
        return True
    # 小鸟常只占几个百分点，P10 已落在水面或天空上。要求暗部与背景间有明显断层，
    # 避免把从暗到亮连续分布的普通高调照片也当作逆光。
    return bool(middle > .55 and p90 > .8 and p1 < .22 and p10 > .48
                and np.mean((luma >= .25) & (luma <= .48)) < .04)


def _natural_levels(rgb, *, backlit):
    """One shared RGB mapping; automatic contrast must not rebalance channels."""
    params = adjustment_defaults("levels")
    if backlit:
        return params
    # 合并直方图估算最多两倍反差。用每个通道仍有细节的最暗、最亮样本限制
    # 输入端点，预留舍入和后续曲线的余量，尤其不能把一整片同色羽毛裁到纯白。
    black, white = np.percentile(rgb, [.1, 99.9])
    if white - black < .5:
        black = max(0., min(float((black + white) / 2) - .25, .5))
        white = black + .5
    interior = rgb[(rgb > 0) & (rgb < 1)]
    if not interior.size:
        return params
    black = max(0., min(black, interior.min() - .006))
    white = min(1., max(white, interior.max() + .006))
    params["master"].update(in_black=round(float(black), 3), in_white=round(float(white), 3))
    return params


def _contrast_curve(inputs, low, p10, p90, high, glare):
    """按直方图的主体宽度和两侧尾部，分配暗部、中灰、高光的反差。"""
    shadow_x, middle, light_x = inputs
    spread = p90 - p10
    # 一侧有成片细节、另一侧很短时，中位数更可能代表大面积背景。
    # 对称的窄分布（纯天空、噪声）没有这种证据。普通照片随主体变宽平滑退出。
    tail = (p10 - low) - (high - p90)
    isolated = np.clip((abs(tail) - .08) / .16, 0., 1.) * np.clip((.25 - spread) / .15, 0., 1.)
    center = middle + isolated * ((low + high) / 2 - middle)
    dim = np.clip(.42 - center, 0., .36)
    bright = np.clip(center - .58, 0., .36)

    # 一般低反差画面加深 S 形。欠曝主要提中灰，仅在确实很暗时同步抬起暗部，
    # 避免晚霞等低调画面的黑色也跟着发灰。高反差画面仍分别照顾两端。
    flat = np.clip((.65 - spread) / .35, 0., 1.) * np.clip((spread - .08) / .12, 0., 1.)
    wide = np.clip((spread - .8) / .12, 0., 1.)
    lift = dim * (.08 + .44 * np.clip((.25 - center) / .13, 0., 1.))
    shadow = lift - .16 * bright + .045 * wide
    mid = .64 * dim - .47 * bright
    light = .25 * dim * (1 - glare) - .28 * bright - .10 * dim * glare - .035 * wide

    # S 形陡段覆盖小主体，把背景放在斜率较缓的一侧，避免放大天空噪声。
    # 仅在对应方向还有余量时拉开层次，尤其保护接近饱和的单色通道。
    contrast = .07 * flat * (1 - isolated)
    shadow -= contrast * np.clip((p10 - .10) / .16, 0., 1.)
    light += contrast * np.clip((.90 - p90) / .16, 0., 1.) * (1 - glare)
    dark_room = isolated * np.clip((low - .10) / .20, 0., 1.)
    light_room = isolated * np.clip((.90 - high) / .20, 0., 1.) * (1 - glare)
    # 背景侧两个点常靠得很近，中灰与相邻点一起移动，避免其中一点顶到手动上限。
    if tail > 0:
        shadow_x += isolated * (np.clip(low, .13, .25) - shadow_x)
        shadow -= .04 * dark_room
        mid += .13 * light_room
        light += .095 * light_room
    else:
        light_x += isolated * (np.clip(high, .75, .87) - light_x)
        shadow -= .095 * dark_room
        mid -= .13 * dark_room
        light += .04 * light_room
    return ToneCurve.fit((shadow_x, middle, light_x), (shadow, mid, light))


def _protect_hues(curve, rgb, *, limit):
    """在当前像素上试算 RGB 总曲线，限制它给有色区域带来的色相偏移。"""
    if not any(curve.offsets):
        return curve
    # 近灰像素的色相不稳定，少量彩色噪点也不应决定全图强度。
    channels = np.sort(rgb, axis=1)
    colors = channels[channels[:, 2] - channels[:, 0] >= .15]
    if len(colors) < max(32, len(rgb) * .05):
        return curve
    colors = colors[::math.ceil(len(colors) / 8192)]

    def sector(values):
        # 单调总曲线保持通道次序，色相始终在同一 60° 扇区内。两次相减取绝对值
        # 即可得到偏移，不需要按主色分支，也没有 0° 和 360° 的绕回问题。
        low, mid, high = values.T
        return 60 * (mid - low) / (high - low)

    original = sector(colors)
    while True:
        x, y = zip(*spline_samples(curve.points, 255))
        drift = np.percentile(np.abs(sector(np.interp(colors, x, y)) - original), 90)
        if drift <= limit:
            return curve
        # 三点一起减弱，按面板实际整数值重新检查。峰值每次至少降低一档。
        peak = max(map(abs, curve.offsets))
        target = min(peak - 1, round(peak * limit / drift))
        if target <= 2:
            return ToneCurve(curve.inputs)
        curve = ToneCurve.fit(np.asarray(curve.inputs) / 255, np.asarray(curve.offsets) * (target / peak / 255))


def _natural_curve(rgb, luma, *, backlit):
    """Correct residual tones once, with visible master-curve control points."""
    params = adjustment_defaults("curves")
    # 排除两端各 0.5% 的极值。小图尽量排除 32 个样本，最多到 P10／P90。
    tail = min(10., max(.5, 100 * 32 / len(luma)))
    low, p10, shadow, middle, light, p90, high = np.percentile(luma, [tail, 10, 15, 50, 85, 90, 100 - tail])
    # 晚霞等场景中，单个通道可能比亮度先饱和。
    channel_peak = np.percentile(rgb.max(axis=1), 98)
    glare = np.clip((channel_peak - .88) / .1, 0., 1.)
    if backlit:
        # 中灰不随天空压低。按暗主体自身的亮度定位提亮点，给水面反光留出层次。
        dark = luma[luma < .3]
        shadow = np.clip(np.median(dark) if dark.size else .15, .13, .23)
        curve = ToneCurve.fit((shadow, middle, light), (.085, 0., -.025 * glare))
    else:
        curve = _contrast_curve((shadow, middle, light), low, p10, p90, high, glare)
        # 晚霞等画面中位数偏暗，亮度层次却已充分。这类画面优先保留原色。
        balanced = p90 - p10 >= .55 and .2 <= middle <= .8
        curve = _protect_hues(curve, rgb, limit=1. if balanced else 3.)
    if any(curve.offsets):
        params["master"] = [dict(input=x, output=y) for x, y in curve.points]
    return params


def _neutral_color_balance(rgb):
    """Return a small correction only for consistent, well-supported midtones.

    Low chroma alone is not proof of a neutral object. Require evidence across
    three tonal bands and agreement within/between them; bright skies, isolated
    patches and mixed casts must not drive a global channel-gamma correction.
    None means insufficient evidence; a zero vector means confidently neutral.
    """
    if len(rgb) < 96:
        return None
    luma = rgb @ np.array([.2126, .7152, .0722])
    neutral = ((luma >= .15) & (luma < .75)
               & (np.ptp(rgb, axis=1) <= .12 * np.maximum(rgb.max(axis=1), .01)))
    if neutral.sum() < max(96, math.ceil(len(rgb) * .05)):
        return None
    samples, values = rgb[neutral], luma[neutral]
    colors = np.log(samples / values[:, None])
    if np.ptp(np.percentile(colors, [10, 90], axis=0), axis=0).max() > .04:
        return None
    centers, casts = [], []
    for low, high in ((.15, .35), (.35, .55), (.55, .75)):
        band = (values >= low) & (values < high)
        if band.sum() < max(32, math.ceil(len(rgb) * .01)):
            return None
        centers.append(np.median(samples[band], axis=0))
        casts.append(np.median(colors[band], axis=0))
    if np.ptp(casts, axis=0).max() > .025:
        return None
    # 三个亮度区间等权拟合，防止面积最大的天空／墙面主导；只做一半校正。
    centers = np.asarray(centers)
    logs = np.log(centers)
    targets = np.log(centers @ np.array([.2126, .7152, .0722]))
    powers = np.sum(logs * targets[:, None], axis=0) / np.sum(logs * logs, axis=0)
    sliders = -100 * np.log2(powers)
    sliders -= (sliders.max() + sliders.min()) / 2
    sliders *= .5
    # 按同一比例限制强度，不分别截断各通道；最多 ±6，避免暗部被 gamma 放大色偏。
    peak = float(np.abs(sliders).max())
    if peak > 6:
        sliders *= 6 / peak
    return [round(float(value)) for value in sliders]


def auto_basic_parameters(rgba, kind, *, backlit=None, allow_color_balance=True):
    """Coordinate endpoint contrast, one tonal curve and evidence-based color.

    Brightness/contrast, exposure and vibrance remain neutral instead of each
    pushing toward another histogram/saturation target. Every returned value is
    an ordinary, editable parameter in that group's displayed units.
    """
    if kind not in AUTO_BASIC_KINDS:
        raise ValueError("不支持自动调节的参数组")
    params = adjustment_defaults(kind)
    if kind in {"brightnessContrast", "exposure", "vibrance"}:
        return params
    rgb = _sample_rgb(rgba)
    if len(rgb) < 32 or np.ptp(np.percentile(rgb, [.5, 99.5], axis=0), axis=0).max() < .03:
        return params
    luma = rgb @ np.array([.2126, .7152, .0722])
    if backlit is None:
        backlit = _is_backlit(luma)
    if kind == "levels":
        return _natural_levels(rgb, backlit=backlit)
    if kind == "curves":
        return _natural_curve(rgb, luma, backlit=backlit)
    if kind == "colorBalance" and allow_color_balance and not backlit:
        sliders = _neutral_color_balance(rgb)
        if sliders is not None:
            params["midtones"] = sliders
    return params


def _prepare_all_adjustments(state, *, cache=None, cancelled=None, developed=None):
    """Recompute the first group of each basic kind, preserving step order/IDs.

    Additional instances and creative effects remain untouched. Missing groups
    occupy the same insertion slots as the panel; identity placeholders are not
    saved. Every group is estimated from the real pipeline's preceding effects.
    """
    from .cache import ImageCache
    from .pipeline import render_recipe
    from .storage import PhotoEditState

    check_cancelled(cancelled)
    snapshot = PhotoEditState.from_dict(state.source, state.to_dict())
    original = snapshot.current.recipe.validated()
    if not can_auto_adjust(original):
        raise ValueError("最多支持 64 个步骤；请为缺少的基础调节组腾出位置后重试。")
    planned = original.validated()
    old_ids = {step.id for step in planned.steps}
    ranks = {kind: index for index, kind in enumerate(ADJUSTMENT_TITLES)}
    targets = {}
    for kind in AUTO_BASIC_KINDS:
        step = next((step for step in planned.steps if step.kind == kind), None)
        if step is None:
            step = AdjustmentStep(kind, adjustment_defaults(kind), enabled=False)
            step.id = _BASIC_PREFIX + step.id
            index = next((i for i, other in enumerate(planned.steps) if ranks[other.kind] > ranks[kind]), len(planned.steps))
            planned.steps.insert(index, step)
        targets[step.id] = kind
    # CLI 也保留代理缓存：六个分析阶段只解码一次，不在每组重读 RAW。
    cache = cache if cache is not None else ImageCache()
    prefix = []
    updated_ids = []
    backlit = None
    allow_color_balance = False
    for step in planned.steps:
        check_cancelled(cancelled)
        if step.id in targets:
            snapshot.current.recipe.steps = list(prefix)
            preview = render_recipe(snapshot, proxy=True, cache=cache, cancelled=cancelled,
                                    developed=developed, histogram=False)
            if backlit is None:
                # 一轮内固定场景判断：不能因前一组已抬起暗部，后一组又当作过曝压回去。
                original_rgb = _sample_rgb(preview.rgba)
                backlit = _is_backlit(original_rgb @ np.array([.2126, .7152, .0722]))
                # 原始分析没有可靠中性色时，不能把提亮后碰巧落入阈值的颜色当作依据。
                allow_color_balance = not backlit and _neutral_color_balance(original_rgb) is not None
            step.params = auto_basic_parameters(preview.rgba, step.kind, backlit=backlit,
                                                allow_color_balance=allow_color_balance)
            step.enabled = step.params != adjustment_defaults(step.kind)
            if step.enabled or step.id in old_ids:
                prefix.append(step)
                updated_ids.append(step.id)
        else:
            prefix.append(step)
    check_cancelled(cancelled)
    planned.steps = prefix
    recipe = planned.validated()
    return AutoAdjustmentResult(recipe, "all", recipe != original, tuple(updated_ids))
