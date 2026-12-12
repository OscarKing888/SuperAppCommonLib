"""随包品牌 LUT 的原始文件、RGB 轴顺序以及两处入口的像素一致性。"""
import hashlib
from itertools import product

import numpy as np
import pytest

from app_common.image_processing_types import ImageProcessingCancelled
from app_common.photo_edit import brand_luts
from app_common.photo_edit.model import AdjustmentStep, Recipe
from app_common.photo_edit.native import render_pixels


ORIGINAL_HASHES = {
    "bird_n": "794ad236d52e2e888e8d37b2fa01b6d3250686243b51c02fa0b19bed523bb557",
    "bird_c": "0599e3f4687718f3f23540b706c92134e60d63dccaefc5eae8564ed6a2dfa642",
    "bird_f": "e9b1400ac6399e5ec31a95f197455af08e5e58177a2905e6d4a4a9b986070a5c",
    "land_n": "5d860e1f84eeb7c58f849d91bf01e5b54db10f06e338934e43a183862539f277",
    "land_c": "45da593563ce142029559e5858c19f872e07e78fa9fff79eedae3238fd1c2ac6",
    "land_f": "4075a9960c5b4624d43c89fdc926f843fd910a025dfe5828403b0d2690c27181",
    "fuji-pro400h": "079d0a2e4b13bfebe6f68c915c9da0b947b8d28c79f4d4d938e1e4136ce8054d",
    "fuji-astia-100f": "bce2a860ee5416b346d1316327917484943c4d55923abbfc83917036d98550b6",
}


@pytest.mark.parametrize("key", ORIGINAL_HASHES)
def test_bundled_tables_and_interpolation_against_file(key):
    assert brand_luts.BRAND_LUTS.keys() == ORIGINAL_HASHES.keys()
    path = brand_luts.brand_lut_path(key)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == ORIGINAL_HASHES[key]
    pytest.importorskip("app_common.photo_edit._native")
    headers = ("#", "TITLE", "LUT_3D_SIZE", "DOMAIN_MIN", "DOMAIN_MAX")
    table = np.loadtxt(path, comments=headers, encoding="utf-8").reshape(33, 33, 33, 3)
    pixels = np.random.default_rng(42).integers(0, 65536, (20, 32, 3), dtype=np.uint16)
    pixels[0, :8] = list(product((0, 65535), repeat=3))
    # .cube 文件每行都是 RGB 输出，输入索引则按红、绿、蓝从快到慢变化。
    position = pixels[..., ::-1] * (32.0 / 65535)
    low = np.minimum(position.astype(int), 31)
    fraction = position - low
    expected = np.zeros_like(pixels, dtype=float)
    for corner in product((0, 1), repeat=3):
        indices = (low + corner).transpose(2, 0, 1)
        weight = np.where(corner, fraction, 1 - fraction).prod(axis=-1)
        expected += table[tuple(indices)] * weight[..., None]
    master = brand_luts.apply_brand_lut(pixels, key)
    np.testing.assert_allclose(master, np.rint(expected * 65535), rtol=0, atol=1)
    rgba = np.ones((*pixels.shape[:2], 4), np.float32)
    rgba[..., :3] = pixels / 65535
    result = render_pixels(rgba, Recipe(steps=[AdjustmentStep("colorLookup", {"builtin": key})]))
    np.testing.assert_array_equal(np.rint(result[..., :3] * 65535), master)
    np.testing.assert_array_equal(result[..., 3], rgba[..., 3])


def test_banded_render_can_cancel_before_publishing():
    pytest.importorskip("app_common.photo_edit._native")
    source = np.full((513, 2048, 3), 24000, np.uint16)
    checkpoints = iter((False, False, True))
    with pytest.raises(ImageProcessingCancelled):
        brand_luts.apply_brand_lut(source, "bird_n", cancelled=lambda: next(checkpoints))
    assert np.all(source == 24000)


def test_rgb16_master_rejects_float_pixels():
    with pytest.raises(ValueError, match="16 位"):
        brand_luts.apply_brand_lut(np.ones((2, 3, 3), dtype=np.float32), "bird_n")


def test_parallel_tiles_match_serial_including_last_short_band(monkeypatch):
    pytest.importorskip("app_common.photo_edit._native")
    pixels = np.random.default_rng(51).integers(0, 65536, (1025, 2048, 3), dtype=np.uint16)
    monkeypatch.setattr(brand_luts.os, "cpu_count", lambda: 1)
    expected = brand_luts.apply_brand_lut(pixels, "fuji-astia-100f")
    monkeypatch.setattr(brand_luts.os, "cpu_count", lambda: 4)
    np.testing.assert_array_equal(brand_luts.apply_brand_lut(pixels, "fuji-astia-100f"), expected)
