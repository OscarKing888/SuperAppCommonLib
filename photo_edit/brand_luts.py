"""显影后的 SDR sRGB 图像使用的品牌风格预设。"""
from functools import lru_cache
import json
from pathlib import Path


_LUT_ARCHIVE = {
    "fuji-pro400h": "人像 · 富士 Pro 400H",
    "fuji-astia-100f": "人像 · 富士 Astia 100F",
}

BRAND_LUTS = {
    "bird_n": "拍鸟 · 尼康 Standard",
    "bird_c": "拍鸟 · 佳能 Standard",
    "bird_f": "拍鸟 · 富士 PROVIA",
    "land_n": "风景 · 尼康 Landscape",
    "land_c": "风景 · 佳能 Landscape",
    "land_f": "风景 · 富士 Velvia",
    **_LUT_ARCHIVE,
}


def brand_lut_path(key):
    if key not in BRAND_LUTS:
        raise ValueError(f"未知品牌风格 LUT：{key}")
    collection = "lut_archive" if key in _LUT_ARCHIVE else "a1_looks"
    return Path(__file__).with_name(collection) / f"{key}.cube"


def _parse_brand_lut(filename, data):
    from .native import backend

    parsed = json.loads(backend().load_lut_json(filename, data.removeprefix(b"\xef\xbb\xbf")))
    return {field: parsed[field] for field in ("name", "size", "lut")}


@lru_cache(maxsize=2)
def _load_builtin(key):
    path = brand_lut_path(key)
    return _parse_brand_lut(path.name, path.read_bytes())


def load_brand_lut(key):
    if key in BRAND_LUTS:
        return _load_builtin(key)
    from .local_luts import read_local_lut
    return _parse_brand_lut("local.cube", read_local_lut(key))


def _lut_adjustments(lut):
    from .model import canonical_json

    lookup = dict(lut, tetrahedral=False, dither=False)
    return canonical_json([{"ColorLookup": lookup}])


def validate_brand_lut(filename, data):
    from .catalog import camera_defaults
    from .model import canonical_json
    from .native import backend

    adjustments = _lut_adjustments(_parse_brand_lut(filename, data))
    backend().validate_json(canonical_json(camera_defaults()), adjustments)


def apply_brand_lut(pixels, key, *, cancelled=None):
    """对 RGB16 母片分块使用与调色步骤相同的原生三线性插值。"""
    import numpy as np
    from app_common.image_processing_types import check_cancelled
    from .catalog import camera_defaults
    from .model import canonical_json
    from .native import backend

    check_cancelled(cancelled)
    if pixels.dtype != np.uint16 or pixels.ndim != 3 or pixels.shape[2] != 3 or min(pixels.shape[:2]) == 0:
        raise ValueError("品牌风格 LUT 需要非空的 16 位 sRGB 三通道图像")
    adjustments = _lut_adjustments(load_brand_lut(key))
    camera = canonical_json(camera_defaults())
    height, width = pixels.shape[:2]
    output = np.empty((height, width, 3), dtype=np.uint16)
    rows = max(1, 1_048_576 // width)
    rgba = np.ones((min(rows, height), width, 4), dtype=np.float32)
    for start in range(0, height, rows):
        check_cancelled(cancelled)
        band = pixels[start:start + rows]
        tile = rgba[:len(band)]
        np.divide(band, np.float32(65535), out=tile[..., :3])
        rendered = backend().render(tile, camera, adjustments, 1.0)
        output[start:start + rows] = np.rint(rendered[..., :3] * 65535)
    return output
