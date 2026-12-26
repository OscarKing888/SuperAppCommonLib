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

X100VI_HASHES = {
    "x100vi-reala-ace": "970e5a0c38022f96599330fe203d71ffff0c2adeb78621ce36d6bd32ddc31b1f",
    "x100vi-provia": "f2e0212ed26b29fd169efce30d4b74dc74b9a74c5d713953d3bd232b139798a0",
    "x100vi-classic-chrome": "60e2bb7c70279b010d4636e94449232000bed74f59460b718e9759d6930485a3",
    "x100vi-classic-neg": "325869328f74f14152fef6963b146050fd6ba90399ac370bdc3d122ffa0ce25b",
    "x100vi-astia": "7f4e9dadab69a665ad432cf2aabb53f293bf1e138cf4ae352405bb677d4ac4a7",
    "x100vi-velvia": "92f624d53db3e1c57fcac5e2d988aa9a15513f3688fbb5685a83e45745e73302",
    "x100vi-pro-neg-hi": "dfee5dd5922303659da3f93a2e10ffbd4412a21c674d5b1be383f7fb0dafffa0",
    "x100vi-pro-neg-std": "3611dfb7b00c44008d44617c054daf584e0f2202bcf584b21bf5950e96242dee",
    "x100vi-nostalgic-neg": "7ed81169c646422f854693541881187d6a165a4913da36ea0d7073b40810ec19",
    "x100vi-eterna": "0b9bad63128962dc4bc66136ea38903e89737b2d5ee222ffb7d029b63fcf08be",
    "x100vi-eterna-bleach-bypass": "7dd5a4c92dd4f0e73b59f1798de1a5306c54e852f7f10f57fb5e139aa7bb118d",
    "x100vi-acros": "6aa29e64237a5353833218961d3947c13a1b4c43450f7859a7ec651f162a5d04",
    "x100vi-acros-ye": "b11ac159b5e1df2d3f9bee2f944e14baaafa27010c7d0106605203863a4dd620",
    "x100vi-acros-r": "3728a055fceec9598a39a65236a0a69f6db5709c64273dc2c996d1fbde0bba12",
    "x100vi-acros-g": "3b1c9fa6a1d3b05746edfff32aa3ea6d0eef7e27a85762fdcc310ebb161a967d",
    "x100vi-monochrome": "f5d5708f16b1e1f9acd9b60cdfff0caaeb1174d1c14ad6be468f4c554fcdb64c",
    "x100vi-monochrome-ye": "276667121e695e8038f0c7633ade5d7db69af020c84469658e6bb164ad2f79bb",
    "x100vi-monochrome-r": "820c99f673bbdc8b063ce304decdd8afd644b3423da5f249a0c27cd81ac12d4f",
    "x100vi-monochrome-g": "1f5f5cd0beb6992ee33bab0bd7a4b133bc9753af3cb59f0babd5205263babe3c",
    "x100vi-sepia": "f075ae53c19e2f8e393a784340a21bd0ebbd1187efe3b43b22a742af41c76406",
}


XT5_HASHES = {
    "xt5-dr200-v1-reala-ace": "4d020fe14a6525aadd93d535e2e7098d0bffe5511bf2a7b811ffd6e41c1ddf1e",
    "xt5-dr200-v1-provia": "dae755408dffe9bbf4bf0848380927235ce9a2d34a38aa63abfb6ebc44944925",
    "xt5-dr200-v1-classic-chrome": "3feb3a314851d36445d505a0ff734e8eb12e10b7cd8af04f5445377de5edd4c1",
    "xt5-dr200-v1-classic-neg": "e53ea74a788f1e454d0689a67351245155cd2b0b1dc464d34ce5bfda099eb53a",
    "xt5-dr200-v1-astia": "0cbc2786dcd6186f337e7107106972f378b565cf5755e0089bf7ee920b9358a6",
    "xt5-dr200-v1-velvia": "8a8d55c190f83910beab3cad0926de305283f2f0285ae266a658492c2c17a33f",
    "xt5-dr200-v1-pro-neg-hi": "f483f86424f0cdb1ee589a191597d8507dbe5b6a4a4072d4325b8b3f5c730561",
    "xt5-dr200-v1-pro-neg-std": "95539d0f59eb3020663c1e66232ed96e7820084ec348d25024a9e5c587a8f66a",
    "xt5-dr200-v1-nostalgic-neg": "59cbfecdc50e5b2c3b64a391aba7e626b9e67d7256b5baa2692e86398bb7a2f7",
    "xt5-dr200-v1-eterna": "0f96f6de73ecbcbfc9cd95d8ac4156ecc0a0c51fcd8a789fa23a43e312ea9725",
    "xt5-dr200-v1-eterna-bleach-bypass": "b2c7a2c051a7609b0fad072a4ca507b48661852b85e390a53aab8090dca106cd",
    "xt5-dr200-v1-acros": "2ca3d0bee45a4dedc078e6574a55bb6a7a08c30752b4983d67edd3464cf07894",
    "xt5-dr200-v1-acros-ye": "fe7173594f69e1174c5cf6eef8d09b937493d3d4c6e167b1b9b00f0a5ae19a6d",
    "xt5-dr200-v1-acros-r": "27c94ea673090eee757ce16e16592c201078a2975a92f526ffda72cab8ea7505",
    "xt5-dr200-v1-acros-g": "ce000cbddee1206d1e95e31db918671b079f225209a92803bef45fe7d3f2eef4",
    "xt5-dr200-v1-monochrome": "830eda4789b9e8547adf51e6ba63732ffc4d76163803ea6575fe4dcf970b59b0",
    "xt5-dr200-v1-monochrome-ye": "d79f6072ed645d7c06faff3f0ad8e7773171877f3267b6b00d170de172ece5b4",
    "xt5-dr200-v1-monochrome-r": "cf0b14667b0177ae823c9f5aadff8e03d3332c0cbdd661df0e1ff7d896055b24",
    "xt5-dr200-v1-monochrome-g": "770b43ffad3ab873e46ba6e891b7c0b511c9a847744f2005bf487ab3bd9c6635",
    "xt5-dr200-v1-sepia": "3d2007411e06aa7b10821491e54cb320a47022f5637fe287eb531ba97795e9ee",
}


def test_x100vi_series_preserves_existing_catalog_and_all_film_ids():
    assert list(brand_luts.BRAND_LUTS) == [*ORIGINAL_HASHES, *X100VI_HASHES, *XT5_HASHES]
    assert list(brand_luts.X100VI_LUTS) == list(X100VI_HASHES)
    assert brand_luts.X100VI_LUTS["x100vi-reala-ace"] == "REALA ACE"
    folder = brand_luts.brand_lut_path("x100vi-reala-ace").parent
    assert {path.stem for path in folder.glob("*.cube")} == X100VI_HASHES.keys()
    assert "RAWmakase contributors" in (folder / "LICENSE-RAWmakase.txt").read_text(encoding="utf-8")
    assert len(set(brand_luts.X100VI_LUTS.values())) == 20


def test_xt5_has_its_own_source_each_film_and_license():
    assert list(brand_luts.XT5_LUTS) == list(XT5_HASHES)
    assert list(brand_luts.XT5_LUTS.values()) == list(brand_luts.X100VI_LUTS.values())
    folder = brand_luts.brand_lut_path("xt5-dr200-v1-reala-ace").parent
    assert {path.stem for path in folder.glob("*.cube")} == XT5_HASHES.keys()
    license_text = (folder / "LICENSE-voronkovsa.txt").read_text(encoding="utf-8")
    for key in XT5_HASHES:
        data = brand_luts.brand_lut_path(key).read_text(encoding="utf-8")
        assert "DR200 fitted" in data and "LUT_3D_SIZE 33" in data
        assert all(f"# {line}" in data for line in license_text.splitlines() if line)
        assert "voronkovsa" in brand_luts.BRAND_LUTS[key]


@pytest.mark.parametrize(("key", "digest"), [*ORIGINAL_HASHES.items(), *X100VI_HASHES.items(), *XT5_HASHES.items()])
def test_bundled_tables_and_interpolation_against_file(key, digest):
    path = brand_luts.brand_lut_path(key)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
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


def test_immutable_adjustment_cache_keeps_separate_builtin_keys_and_skips_dynamic_tables():
    pytest.importorskip("app_common.photo_edit._native")
    pixels = np.array([[[45200, 29000, 7000]]], dtype=np.uint16)
    keys = ("x100vi-reala-ace", "x100vi-acros", "bird_n")
    cache = brand_luts._builtin_adjustments
    cache.cache_clear()
    try:
        samples = [brand_luts.apply_brand_lut(pixels, key) for key in keys]
        assert len({sample.tobytes() for sample in samples}) == len(keys)
        # 三个键已超出浮点列表缓存的容量，重复渲染仍复用完全相同的调整参数。
        for key, sample in zip(keys, samples):
            np.testing.assert_array_equal(brand_luts.apply_brand_lut(pixels, key), sample)
            table = brand_luts.load_brand_lut(key)
            assert cache(key) == brand_luts._lut_adjustments(table)
            np.testing.assert_array_equal(brand_luts.apply_brand_lut(pixels, table), sample)
        info = cache.cache_info()
        assert info.maxsize == len(brand_luts.BRAND_LUTS)
        assert info.misses == info.currsize == len(keys)
        assert info.hits == 2 * len(keys)
    finally:
        cache.cache_clear()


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
