"""显影后的 SDR sRGB 图像使用的品牌风格预设。"""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
import json
import math
import os
from pathlib import Path


_LUT_ARCHIVE = {
    "fuji-pro400h": "人像 · 富士 Pro 400H",
    "fuji-astia-100f": "人像 · 富士 Astia 100F",
}

# 预设与 XMP 只保存稳定 ID。分类中用短名称，合并列表和导出诊断保留机型。
X100VI_LUTS = {
    "x100vi-reala-ace": "REALA ACE",
    "x100vi-provia": "PROVIA",
    "x100vi-classic-chrome": "Classic Chrome",
    "x100vi-classic-neg": "Classic Neg.",
    "x100vi-astia": "ASTIA",
    "x100vi-velvia": "Velvia",
    "x100vi-pro-neg-hi": "PRO Neg. Hi",
    "x100vi-pro-neg-std": "PRO Neg. Std",
    "x100vi-nostalgic-neg": "Nostalgic Neg.",
    "x100vi-eterna": "ETERNA",
    "x100vi-eterna-bleach-bypass": "ETERNA Bleach Bypass",
    "x100vi-acros": "ACROS",
    "x100vi-acros-ye": "ACROS + Ye",
    "x100vi-acros-r": "ACROS + R",
    "x100vi-acros-g": "ACROS + G",
    "x100vi-monochrome": "Monochrome",
    "x100vi-monochrome-ye": "Monochrome + Ye",
    "x100vi-monochrome-r": "Monochrome + R",
    "x100vi-monochrome-g": "Monochrome + G",
    "x100vi-sepia": "Sepia",
}

# 同一套胶片的另一独立来源。ID 包含动态范围与版本，以免后来的色卡实测覆盖旧配方。
XT5_LUTS = {key.replace("x100vi-", "xt5-dr200-v1-"): name for key, name in X100VI_LUTS.items()}
XT5_TAG = "DR200 拟合 · voronkovsa"

BRAND_LUTS = {
    "bird_n": "拍鸟 · 尼康 Standard",
    "bird_c": "拍鸟 · 佳能 Standard",
    "bird_f": "拍鸟 · 富士 PROVIA",
    "land_n": "风景 · 尼康 Landscape",
    "land_c": "风景 · 佳能 Landscape",
    "land_f": "风景 · 富士 Velvia",
    **_LUT_ARCHIVE,
    **{key: f"X100VI · {label}" for key, label in X100VI_LUTS.items()},
    **{key: f"X-T5 · {label} · {XT5_TAG}" for key, label in XT5_LUTS.items()},
}


def brand_lut_path(key):
    if key not in BRAND_LUTS:
        raise ValueError(f"未知品牌风格 LUT：{key}")
    if key in X100VI_LUTS:
        collection = "fuji_x100vi"
    elif key in XT5_LUTS:
        collection = "fuji_xt5_dr200"
    elif key in _LUT_ARCHIVE:
        collection = "lut_archive"
    else:
        collection = "a1_looks"
    return Path(__file__).with_name(collection) / f"{key}.cube"


def checked_cube_data(data):
    """原生解析器会跳过无法解析的列。导入前先防止坏数据被当作另一张有效色表。"""
    data = data.removeprefix(b"\xef\xbb\xbf")
    headers = set()
    for number, line in enumerate(BytesIO(data), start=1):
        parts = line.partition(b"#")[0].split()
        if not parts:
            continue
        key = parts[0]
        if key[:1] in b"0123456789+.-":
            if len(parts) != 3:
                raise ValueError(f"第 {number} 行需要三个 RGB 数值")
            continue
        if key not in (b"LUT_3D_SIZE", b"LUT_1D_SIZE", b"DOMAIN_MIN", b"DOMAIN_MAX",
                       b"LUT_3D_INPUT_RANGE", b"LUT_1D_INPUT_RANGE"):
            continue
        if key in headers:
            raise ValueError(f"第 {number} 行重复声明 {key.decode()}")
        headers.add(key)
        if key.endswith(b"_SIZE"):
            if len(parts) != 2 or not parts[1].isdigit():
                raise ValueError(f"第 {number} 行 LUT 尺寸无效")
            continue
        expected = 2 if key.endswith(b"_RANGE") else 3
        try:
            limits = [float(v) for v in parts[1:]]
        except ValueError as exc:
            raise ValueError(f"第 {number} 行 LUT 输入范围无效") from exc
        if len(limits) != expected or b"_" in b"".join(parts[1:]) or not all(map(math.isfinite, limits)):
            raise ValueError(f"第 {number} 行 LUT 输入范围无效")
    if {b"LUT_1D_SIZE", b"LUT_3D_SIZE"} <= headers:
        raise ValueError("请使用单独的 3D 或 1D 色表，暂不支持组合 LUT")
    if ((b"LUT_1D_INPUT_RANGE" in headers and b"LUT_3D_SIZE" in headers) or
            (b"LUT_3D_INPUT_RANGE" in headers and b"LUT_1D_SIZE" in headers)):
        raise ValueError("LUT 输入范围与色表维度不一致")
    return data


def _parse_brand_lut(filename, data):
    from .native import backend

    parsed = json.loads(backend().load_lut_json(filename, checked_cube_data(data)))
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


@lru_cache(maxsize=len(BRAND_LUTS))
def _builtin_adjustments(key):
    # 风格条按顺序遍历所有内置项。只保留最终 JSON，避免反复解析文件和编码浮点列表。
    return _lut_adjustments(_load_builtin(key))


def validate_brand_lut(filename, data):
    from .catalog import camera_defaults
    from .model import canonical_json
    from .native import backend

    adjustments = _lut_adjustments(_parse_brand_lut(filename, data))
    backend().validate_json(canonical_json(camera_defaults()), adjustments)


def apply_brand_lut(pixels, key, *, cancelled=None):
    """对 RGB16 母片使用原生三线性插值。支持库中的键或按当前原片生成的内存表。"""
    import numpy as np
    from app_common.image_processing_types import check_cancelled
    from .catalog import camera_defaults
    from .model import canonical_json
    from .native import backend

    check_cancelled(cancelled)
    if pixels.dtype != np.uint16 or pixels.ndim != 3 or pixels.shape[2] != 3 or min(pixels.shape[:2]) == 0:
        raise ValueError("品牌风格 LUT 需要非空的 16 位 sRGB 三通道图像")
    if isinstance(key, dict):
        adjustments = _lut_adjustments(key)
    elif key in BRAND_LUTS:
        adjustments = _builtin_adjustments(key)
    else:
        # 个人库可能被删除或损坏，每次重新读取并校验原始内容。
        adjustments = _lut_adjustments(load_brand_lut(key))
    camera = canonical_json(camera_defaults())
    height, width = pixels.shape[:2]
    output = np.empty((height, width, 3), dtype=np.uint16)
    rows = max(1, 1_048_576 // width)
    workers = max(1, min(4, os.cpu_count() or 1, height // rows))
    render = backend().render

    def render_bands(index):
        # LUT 逐点采样，无须重叠边缘。每个线程复用自己的输入缓冲，直接写入互不重叠的行。
        rgba = np.ones((min(rows, height), width, 4), dtype=np.float32)
        for start in range(index * rows, height, workers * rows):
            check_cancelled(cancelled)
            band = pixels[start:start + rows]
            tile = rgba[:len(band)]
            np.divide(band, np.float32(65535), out=tile[..., :3])
            rendered = render(tile, camera, adjustments, 1.0)
            rgb = rendered[..., :3]
            np.multiply(rgb, np.float32(65535), out=rgb)
            np.rint(rgb, out=output[start:start + rows], casting="unsafe")

    if workers == 1:
        render_bands(0)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(render_bands, range(workers)))
    return output
