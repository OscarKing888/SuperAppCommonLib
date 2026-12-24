"""High-depth editing pipeline. All entry points here must run off the GUI thread."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
import json
import logging
from pathlib import Path
import threading
from typing import Protocol

import numpy as np
from PIL import Image

from app_common.image_formats import RAW_IMAGE_EXTENSIONS
from app_common.image_pixels import decode_embedded_jpeg, decode_image, probe_image
from app_common.image_processing_types import ImageProcessingCancelled, check_cancelled
from app_common.exif_io.photo_meta import PhotoMetaDataXMP
from .assets import load_asset
from .cache import ImageCache
from .model import ALGORITHM_VERSION, Recipe
from .native import render_pixels
from .storage import PhotoEditState, fingerprint, EditConflict

_FULL_SLOT = threading.Semaphore(1)
PROXY_SIDE = 900
MAX_PIXELS = 64_000_000


class DevelopedInput(Protocol):
    """由显影会话提供的只读母片。临时工作目录和 Qt 对象不进入照片配方。"""
    key: str
    label: str
    size: tuple[int, int]
    provenance: dict

    def validate(self) -> None: ...
    def read_rgba(self, cancelled) -> np.ndarray: ...


@dataclass
class RenderResult:
    rgba: np.ndarray
    full_size: tuple[int,int]
    source: str
    input_path: str
    recipe_signature: str
    before: bool
    approximate: bool
    camera_crop: tuple | None = None
    histogram: dict | None = None
    input_kind: str = ""


def resolve_input(state: PhotoEditState) -> Path:
    return resolve_input_geometry(state)[0]


def resolve_input_geometry(state: PhotoEditState, developed: DevelopedInput | None = None):
    source = Path(state.source)
    if fingerprint(source) != state.fingerprint:
        raise EditConflict("源照片已变化，未使用过期编辑记录")
    if developed is not None:
        developed.validate()
        return source, None
    entry = state.current
    if entry.mode == "original":
        return source,None
    target = Path(entry.path)
    if not target.is_absolute():
        target = source.parent/target
    if fingerprint(target) != entry.fingerprint:
        raise EditConflict("所选降噪版本已变化，请明确选择新的降噪版本")
    metadata = PhotoMetaDataXMP().read(str(target))
    def field(name):
        return metadata.get("XMP-superpicky:"+name)
    recorded = field("denoise_source_path")
    if (not recorded or os.path.normcase(os.path.abspath(recorded)) != os.path.normcase(os.path.abspath(source))
            or str(field("denoise_source_size")) != str(state.fingerprint["size"])
            or str(field("denoise_source_mtime_ns")) != str(state.fingerprint["mtimeNs"])):
        raise EditConflict("降噪成片的来源记录不匹配，未把其他照片作为编辑底图")
    raw_crop = field("denoise_camera_crop")
    crop = json.loads(raw_crop) if isinstance(raw_crop,str) else raw_crop
    if crop is not None:
        if not isinstance(crop,(list,tuple)) or len(crop)!=4:
            raise EditConflict("降噪成片的画面几何记录无效")
        crop = tuple(float(v) for v in crop)
        if not (0 <= crop[0] < crop[2] <= 1 and 0 <= crop[1] < crop[3] <= 1):
            raise EditConflict("降噪成片的画面几何记录无效")
    return target,crop


def available_memory():
    try:
        import psutil
        return int(psutil.virtual_memory().available)
    except Exception:
        return 4*1024**3


def check_memory(width, height):
    count = int(width)*int(height)
    if width <= 0 or height <= 0 or count > MAX_PIXELS:
        raise ValueError("照片编辑支持最多 6400 万像素；不会缩小正式成片")
    # Conservative estimate covering float RGBA, source/decode buffers and the
    # guided-filter temporaries. One full-resolution operation at a time.
    needed = count*192 + 128*1024**2
    if needed > available_memory()*.75:
        raise MemoryError("可用内存不足以安全处理完整照片，请关闭其他大图任务后重试")


@contextmanager
def full_resolution_slot(cancelled=None):
    while not _FULL_SLOT.acquire(timeout=.05):
        check_cancelled(cancelled)
    try:
        check_cancelled(cancelled)
        yield
    finally:
        _FULL_SLOT.release()


def resize_proxy(rgba, side=PROXY_SIDE):
    height,width = rgba.shape[:2]
    if max(width,height) <= side:
        return rgba
    scale = side/max(width,height)
    size = (max(1,round(width*scale)),max(1,round(height*scale)))
    # Premultiplied float resampling prevents transparent edges bleeding colour.
    alpha = rgba[...,3]
    planes = [rgba[...,i]*alpha for i in range(3)] + [alpha]
    resized = []
    for plane in planes:
        with Image.fromarray(plane) as image:
            with image.resize(size,Image.Resampling.LANCZOS) as output:
                resized.append(np.asarray(output,dtype=np.float32).copy())
    result = np.stack(resized,axis=-1)
    result[...,3] = np.clip(result[...,3],0,1)
    np.divide(result[...,:3],result[...,3,None],out=result[...,:3],where=result[...,3,None]>1e-8)
    result[...,:3][result[...,3]<=1e-8] = 0
    return np.ascontiguousarray(np.clip(result,0,1),dtype=np.float32)


def _decode_file(path, cancelled):
    if path.suffix.lower() in RAW_IMAGE_EXTENSIONS:
        from app_common import thumb_stream
        try:
            data = thumb_stream.get_raw_preview_jpeg(str(path))
            check_cancelled(cancelled)
            if data:
                decoded = decode_embedded_jpeg(
                    data, min_long_edge=thumb_stream.RAW_INPROCESS_PREVIEW_MIN_LONG_EDGE, check_size=check_memory)
                if decoded is not None:
                    return decoded, "embedded-jpeg"
        except (ImageProcessingCancelled, MemoryError):
            raise
        except Exception as exc:
            logging.getLogger(__name__).warning("照片编辑内嵌 JPEG 不可用，改用 RAW 显影 %s: %s", path, exc)
    check_memory(*probe_image(path))
    check_cancelled(cancelled)
    return decode_image(path, cancelled=cancelled), "raw" if path.suffix.lower() in RAW_IMAGE_EXTENSIONS else "file"


def _store_source(cache, key, rgba, size, kind, *, opaque, cancelled):
    # 大幅 JPEG / RGB16 的 float RGBA 可能超过整个缓存。只有能逐值还原时才压成整数，
    # ICC 转换和线性 RAW 显影的高精度结果不会被强制量化。
    if rgba.nbytes > cache.memory_bytes * .65:
        for dtype in (np.uint8, np.uint16):
            # 约五千万像素的 RGB16 加一份 BGRA 显示帧正好能放入默认预算。
            # 只在空间紧张且解码器确认无透明通道时省略全不透明的 alpha。
            itemsize = np.dtype(dtype).itemsize
            tight = rgba.size * (itemsize + 1) > cache.memory_bytes * .95
            values = rgba[..., :3] if opaque and tight else rgba
            if values.size * itemsize > cache.memory_bytes:
                continue
            maximum = np.float32(np.iinfo(dtype).max)
            packed = np.empty(values.shape, dtype=dtype)
            for start in range(0, len(rgba), 128):
                check_cancelled(cancelled)
                rows = slice(start, start+128)
                np.rint(values[rows]*maximum, out=packed[rows], casting="unsafe")
                if not np.array_equal(packed[rows].astype(np.float32)/maximum, values[rows]):
                    break
            else:
                rgba = packed
                break
    cache.put(key, rgba, (size, kind))


def _decode_source(state, *, proxy, cache, cancelled, developed):
    check_cancelled(cancelled)
    path, crop = resolve_input_geometry(state, developed)
    source_key = ["photo-edit-decode-v2", str(path.absolute()), fingerprint(path),
                  developed.key if developed else None]
    key = ImageCache.key([source_key,"proxy"])
    hit = cache.get(key) if cache and proxy else None
    if hit is not None:
        return hit[0], hit[1], path, crop, "proxy", source_key
    full_key = ImageCache.key([source_key,"full"])
    full = cache.get_memory(full_key) if cache else None
    if full is None:
        if developed is not None:
            check_memory(*developed.size)
            rgba = developed.read_rgba(cancelled)
            opaque = True
            kind = "camera-raw"
        else:
            decoded, kind = _decode_file(path, cancelled)
            check_cancelled(cancelled)
            height, width = decoded.rgb.shape[:2]
            opaque = decoded.alpha is None
            rgba = np.empty((height, width, 4), np.float32)
            rgba[..., :3] = decoded.rgb
            rgba[..., 3] = decoded.alpha if decoded.alpha is not None else 1
            del decoded
            if state.current.mode == "denoised":
                kind = "denoised"
        height,width = rgba.shape[:2]
        check_cancelled(cancelled)
        np.clip(rgba,0,1,out=rgba)
        if not np.isfinite(rgba).all():
            raise ValueError("解码结果含有无效像素")
        if fingerprint(path) != source_key[2]:
            raise EditConflict("照片在解码期间已变化")
        size = (width,height)
        if cache:
            _store_source(cache, full_key, rgba, size, kind, opaque=opaque, cancelled=cancelled)
    else:
        rgba,(size,kind) = full
        if rgba.dtype != np.float32:
            check_memory(*size)
            maximum = np.float32(np.iinfo(rgba.dtype).max)
            if rgba.shape[-1] == 3:
                packed = rgba
                rgba = np.empty((*packed.shape[:2], 4), np.float32)
                np.divide(packed, maximum, out=rgba[..., :3])
                rgba[..., 3] = 1
            else:
                rgba = np.divide(rgba, maximum, dtype=np.float32)
    if proxy:
        rgba = resize_proxy(rgba)
        if cache:
            cache.put(key,rgba,size,persist=developed is None)
    return rgba, size, path, crop, kind, source_key


def decode_source(state: PhotoEditState, *, proxy=False, cache=None, cancelled=None, developed=None):
    return _decode_source(state, proxy=proxy, cache=cache, cancelled=cancelled, developed=developed)[:3]


def render_recipe(state: PhotoEditState, *, proxy=True, before=False, cache=None, cancelled=None,
                  developed: DevelopedInput | None = None, histogram=True, prepare_curve=None,
                  asset_source=None) -> RenderResult:
    state = PhotoEditState.from_dict(state.source,state.to_dict())
    asset_source = asset_source or state.source
    with full_resolution_slot(cancelled):
        pixels, size, path, crop, kind, source_key = _decode_source(
            state, proxy=proxy, cache=cache, cancelled=cancelled, developed=developed)
        check_cancelled(cancelled)
        recipe = state.current.recipe
        for step in recipe.steps:
            if step.enabled and step.kind == "colorLookup" and step.params.get("asset"):
                load_asset(asset_source,step.params["asset"])
        signature = recipe.signature()
        key = ImageCache.key([ALGORITHM_VERSION, source_key, signature, before, proxy])
        # 不让一次性的全幅渲染结果挤走下次调节需要的解码底图。
        found = cache.get(key) if cache and proxy else None
        if found is not None:
            result = found[0]
        elif before or recipe.is_identity():
            result = pixels
        else:
            if not proxy:
                check_memory(*size)
            scale = min(pixels.shape[1]/size[0],pixels.shape[0]/size[1])
            def apply(data, part):
                return render_pixels(data, part, pixel_scale=scale,
                                     asset_loader=lambda ref:load_asset(asset_source,ref),cancelled=cancelled)
            # 曲线首先把输入限制到 [0,1]，可以在这里分段。正式结果仍直接使用浮点输入，
            # 屏幕查表缓存不会回流到配方渲染或导出。
            if prepare_curve and not proxy:
                index = next((i for i, s in enumerate(recipe.steps) if s.enabled and s.kind == "curves"), None)
                if index is not None:
                    prefix = Recipe(recipe.camera, recipe.steps[:index], recipe.camera_enabled)
                    if not prefix.is_identity():
                        pixels = apply(pixels, prefix)
                    recipe = Recipe(steps=recipe.steps[index:], camera_enabled=False)
                    prepare_curve(state, prefix, pixels)
            result = apply(pixels, recipe)
            check_cancelled(cancelled)
            if cache and proxy:
                cache.put(key,result,size,persist=developed is None)
        check_cancelled(cancelled)
        # Revalidate inputs after long processing before publishing any result.
        if resolve_input_geometry(state, developed) != (path, crop) or fingerprint(path) != source_key[2]:
            raise EditConflict("渲染期间底图或裁切信息已变化")
        return RenderResult(result,size,state.source,str(path),signature,before,
                            (result.shape[1],result.shape[0]) != size,crop,
                            rgb_histogram(result) if histogram else None, kind)


def rgb_histogram(rgba):
    channels = [np.zeros(256,dtype=np.int64) for _ in range(3)]
    samples = shadows = highlights = 0
    # Bound scratch memory even for full-resolution export/100% previews.
    rows = max(1,262144//max(1,rgba.shape[1]))
    for start in range(0,rgba.shape[0],rows):
        tile = rgba[start:start+rows]
        pixels = tile[...,:3][tile[...,3]>0]
        valid = pixels[np.isfinite(pixels).all(axis=1)]
        for i in range(3):
            channels[i] += np.histogram(valid[:,i],bins=256,range=(0,1))[0]
        samples += len(valid)
        shadows += int(np.any(valid<=0,axis=1).sum())
        highlights += int(np.any(valid>=1,axis=1).sum())
    return dict(channels=channels,samples=samples,shadows=shadows,highlights=highlights)
