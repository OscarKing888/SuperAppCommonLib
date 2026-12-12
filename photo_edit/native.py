"""Lazy native backend. Importing metadata/CLI help never loads Qt or the extension."""
from __future__ import annotations

from functools import lru_cache
import json
import os

from .brand_luts import BRAND_LUTS, load_brand_lut
from .catalog import ADJUSTMENT_VARIANTS, camera_defaults, normalize_camera
from .model import AdjustmentStep, Recipe, canonical_json


class NativeUnavailable(RuntimeError):
    pass


@lru_cache(maxsize=1)
def backend():
    try:
        from . import _native
    except ImportError as exc:
        raise NativeUnavailable("照片编辑原生组件未安装或不匹配。源码环境请运行 app_common/native/photo_edit/tools/build_native.py；安装版请重新安装完整程序。") from exc
    info = json.loads(_native.info_json())
    if info["revision"] != "369704ac551e8e409800e423ff550c353d5522ef" or info["bridgeVersion"] != 1:
        raise NativeUnavailable("照片编辑原生组件版本不匹配，请重新构建或安装")
    return _native


def _native_step(step, asset_loader):
    if step.kind == "invert":
        return "Invert"
    params = dict(step.params)
    if step.kind == "colorLookup":
        asset,builtin = params.pop("asset"),params.pop("builtin")
        lut = None
        if asset:
            if asset_loader is None:
                raise ValueError("需要 LUT 资源加载器")
            name,data = asset_loader(asset)
            lut = json.loads(backend().load_lut_json(name,data))
        elif builtin in BRAND_LUTS:
            lut = load_brand_lut(builtin)
        elif builtin:
            lut = json.loads(backend().load_lut_json("",b"",builtin))
        params.update(name=lut["name"] if lut else "",lut=lut["lut"] if lut else None,size=lut["size"] if lut else 0)
    return {ADJUSTMENT_VARIANTS[step.kind]:params}


def native_steps(recipe: Recipe, *, asset_loader=None):
    return [_native_step(step, asset_loader) for step in recipe.steps if step.enabled]


@lru_cache(maxsize=2)
def _builtin_lookup_json(params):
    # 内置色表随程序发布。复用完整画面已经编码的表，避免首次拖动再序列化数万组三元组。
    return canonical_json(_native_step(AdjustmentStep("colorLookup", json.loads(params)), None))


def _steps_json(recipe, asset_loader, lookup_cache):
    # 外部色表只在一次交互内复用，正式预览与导出仍重新验证文件。
    encoded = []
    for step in recipe.steps:
        if not step.enabled:
            continue
        key = canonical_json(step.params) if step.kind == "colorLookup" else None
        if key is not None and step.params["builtin"]:
            encoded.append(_builtin_lookup_json(key))
            continue
        if key is not None and lookup_cache is not None and key in lookup_cache:
            encoded.append(lookup_cache[key])
            continue
        data = canonical_json(_native_step(step, asset_loader))
        if (key is not None and lookup_cache is not None
                and sum(map(len, lookup_cache.values())) + len(data) <= 16 * 1024**2):
            lookup_cache[key] = data
        encoded.append(data)
    return "[" + ",".join(encoded) + "]"


def render_pixels(pixels, recipe: Recipe, *, pixel_scale=1., asset_loader=None, cancelled=None, lookup_cache=None):
    import numpy as np
    from app_common.image_processing_types import check_cancelled
    recipe = recipe.validated()
    camera = recipe.camera if recipe.camera_enabled else camera_defaults()
    render = backend().render
    source = np.ascontiguousarray(pixels, dtype=np.float32)
    steps = _steps_json(recipe, asset_loader, lookup_cache)
    arguments = (canonical_json(camera), steps, pixel_scale,
                 (lambda:check_cancelled(cancelled)) if cancelled else None)
    # 只有调色步骤逐像素执行。Camera RAW 的局部明暗、锐化、颗粒等始终保留原始画幅。
    # 大色表不重复解析，维度或像素数非法仍交给原生接口统一拒绝。
    workers = min(6, max(1, (os.cpu_count() or 2) // 2))
    # 可见区内的混合调色耗时也会超过一帧，分片更小。普通小图及直方图避免线程开销。
    block = 64_000 if lookup_cache is not None else 1_000_000
    if (source.ndim == 3 and source.shape[2] == 4 and 2 * block <= source.size // 4 <= 64_000_000
            and workers > 1 and camera == camera_defaults() and recipe.steps and len(steps) <= 65536):
        from concurrent.futures import ThreadPoolExecutor
        result = np.empty_like(source)
        # 对齐 4 行使渐变映射的 Bayer 抖动与全幅坐标一致，每个任务独占一段输出。
        rows = max(4, (block // source.shape[1]) // 4 * 4)
        def band(start):
            check_cancelled(cancelled)
            target = slice(start, start + rows)
            result[target] = render(source[target], *arguments)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="photo-color") as pool:
            list(pool.map(band, range(0, len(source), rows)))
    else:
        result = render(source, *arguments)
    for start in range(0,result.shape[0],256):
        check_cancelled(cancelled)
        if not np.isfinite(result[start:start+256]).all():
            raise ValueError("编辑算法返回无效像素，未输出成片")
    return result


def import_settings(camera: dict, xmp: bytes):
    result = json.loads(backend().import_settings_json(canonical_json(camera),xmp))
    # The bridge fixes these pipeline-only fields, while persisted user recipes
    # contain only editable settings. Never re-import a proxy radius scale.
    result["cameraRaw"].pop("pixelScale",None)
    result["cameraRaw"].pop("encodingGamma",None)
    result["cameraRaw"] = normalize_camera(result["cameraRaw"])
    return result


def export_settings(camera: dict) -> bytes:
    return backend().export_settings(canonical_json(camera)).encode("utf-8")
