"""个人 LUT 库保存原文件，按内容去重，并与相机显影共用色表渲染。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
from contextlib import closing

import numpy as np
import pytest

from app_common.photo_edit import local_luts
from app_common.photo_edit.brand_luts import apply_brand_lut, brand_lut_path, load_brand_lut


# 红蓝互换，红色输入索引变化最快。
SWAP = b"LUT_3D_SIZE 2\n0 0 0\n0 0 1\n0 1 0\n0 1 1\n1 0 0\n1 0 1\n1 1 0\n1 1 1\n"


@pytest.fixture
def library(tmp_path, monkeypatch):
    pytest.importorskip("app_common.photo_edit._native")
    monkeypatch.setenv("SUPERVIEWER_LUT_LIBRARY_DIR", str(tmp_path / "个人 LUT"))
    return tmp_path


def test_original_titles_ignore_display_renames_and_missing_headers(library):
    source = library / "下载.cube"
    source.write_bytes('TITLE "原始批次"\n'.encode("utf-8") + SWAP)
    first = local_luts.import_local_lut(source)
    local_luts.update_local_lut(first, "改过的名字")
    source.write_bytes(SWAP)
    second = local_luts.import_local_lut(source)
    assert local_luts.local_lut_titles([first, second]) == {first: "原始批次"}
    assert local_luts.local_lut_titles([second]) == {}
    assert local_luts.local_lut_labels()[first].endswith("改过的名字")


def test_library_survives_source_removal_and_distinguishes_names(library):
    source = library / "人像.CUBE"
    data = b"\xef\xbb\xbf" + SWAP.replace(b"\n", b"\r\n")
    source.write_bytes(data)
    assert local_luts.local_lut_labels() == {} and not local_luts.library_path().exists()
    key = local_luts.import_local_lut(source)
    assert key == "local-" + hashlib.sha256(data).hexdigest()
    renamed = source.rename(library / "改名.cube")
    assert local_luts.import_local_lut(renamed) == key
    renamed.unlink()
    assert local_luts.local_lut_labels() == {key: "本地 · 人像"}
    assert local_luts.read_local_lut(key) == data
    pixels = np.array([[[32768, 12345, 60000]]], dtype=np.uint16)
    np.testing.assert_array_equal(apply_brand_lut(pixels, key), pixels[..., ::-1])
    # 按本机相机配置生成的内存表也必须走相同的原生插值，不在个人库新建条目。
    table = load_brand_lut(key)
    np.testing.assert_array_equal(apply_brand_lut(pixels, table), pixels[..., ::-1])
    assert list(local_luts.local_lut_labels()) == [key]
    source.write_bytes(SWAP.replace(b"0 0 1\n", b"0.5 0 1\n"))
    with ThreadPoolExecutor(max_workers=3) as pool:
        others = list(pool.map(local_luts.import_local_lut, [source] * 3))
    other = others[0]
    assert others == [other] * 3 and other != key
    labels = local_luts.local_lut_labels()
    assert set(labels) == {key, other} and labels[key] != labels[other]
    assert all("人像" in value for value in labels.values())


def test_imported_x100vi_trial_keeps_its_local_id_and_matches_builtin(library):
    # 旧配方按试用版内容摘要寻址，不能把个人库条目转成同名内置项。
    builtin = "x100vi-reala-ace"
    trial = library / "X100VI-REALA-ACE-sRGB-33.cube"
    trial.write_bytes(brand_lut_path(builtin).read_bytes())
    key = local_luts.import_local_lut(trial)
    assert key == "local-" + hashlib.sha256(trial.read_bytes()).hexdigest()
    assert local_luts.local_lut_labels() == {key: "本地 · X100VI-REALA-ACE-sRGB-33"}
    pixels = np.array([[[33800, 8600, 32500]]], dtype=np.uint16)
    expected = apply_brand_lut(pixels, key)
    local_luts.update_local_lut(key, None)
    np.testing.assert_array_equal(apply_brand_lut(pixels, builtin), expected)


def test_personal_lut_rename_and_removal_leave_import_source_alone(library):
    original = library / "校色表.cube"
    original.write_bytes(SWAP)
    key = local_luts.import_local_lut(original)
    local_luts.update_local_lut(key, "  白腹鸫 · 低饱和  ")
    assert local_luts.local_lut_labels()[key] == "本地 · 白腹鸫 · 低饱和"
    assert local_luts.read_local_lut(key) == SWAP
    for bad in ("   ", "a\nb", "鸫" * 81):
        with pytest.raises(ValueError):
            local_luts.update_local_lut(key, bad)
    with pytest.raises(ValueError):
        local_luts.update_local_lut("bird_n", None)
    local_luts.update_local_lut(key, None)
    assert local_luts.local_lut_labels() == {}
    assert original.read_bytes() == SWAP
    assert local_luts.import_local_lut(original) == key


@pytest.mark.parametrize("name,data,error", [
    ("错.txt", SWAP, ".cube"),
    ("不完整.cube", SWAP[:-6], "entries"),
    ("范围.cube", b"DOMAIN_MAX 2 2 2\n" + SWAP, "domain"),
    ("范围损坏.cube", b"LUT_3D_INPUT_RANGE 0 invalid\n" + SWAP, "输入范围"),
    ("维度不符.cube", b"LUT_1D_INPUT_RANGE 0 1\n" + SWAP, "维度"),
    ("重复尺寸.cube", b"LUT_3D_SIZE 3\n" + SWAP, "重复声明"),
    ("组合.cube", b"LUT_1D_SIZE 2\n" + SWAP, "组合 LUT"),
    ("错列.cube", SWAP.replace(b"0 1 0", b"0 bad 1 0"), "RGB"),
    ("空.cube", b"", "LUT_3D_SIZE"),
])
def test_invalid_cube_never_publishes_a_preset(library, name, data, error):
    source = library / name
    source.write_bytes(data)
    with pytest.raises(ValueError, match=error):
        local_luts.import_local_lut(source)
    assert local_luts.local_lut_labels() == {} and not local_luts.library_path().exists()


def test_color_lookup_import_uses_the_same_cube_checks(library):
    from app_common.photo_edit.assets import ASSET_DIRECTORY, import_lut

    photo = library / "原片.png"
    photo.touch()
    source = library / "人像.CUBE"
    source.write_bytes(SWAP.replace(b"0 1 0", b"0 bad 1 0"))
    with pytest.raises(ValueError, match="RGB"):
        import_lut(photo, source)
    assert not (library / ASSET_DIRECTORY).exists()
    source.write_bytes(b"\xef\xbb\xbfLUT_1D_SIZE 2\n0 0 0\n1 1 1\n")
    reference = import_lut(photo, source)
    assert (library / reference["path"]).is_file()


def test_damaged_copy_is_detected_and_reimport_repairs_it(library):
    source = library / "曲线.cube"
    source.write_bytes(SWAP)
    key = local_luts.import_local_lut(source)
    pixels = np.array([[[60000, 10000, 30000]]], dtype=np.uint16)
    np.testing.assert_array_equal(apply_brand_lut(pixels, key), pixels[..., ::-1])
    with closing(sqlite3.connect(local_luts.library_path())) as db, db:
        db.execute("UPDATE luts SET data = ? WHERE id = ?", (b"damaged", key))
    with pytest.raises(ValueError, match="校验"):
        local_luts.read_local_lut(key)
    with pytest.raises(ValueError, match="校验"):
        apply_brand_lut(pixels, key)
    assert local_luts.import_local_lut(source) == key
    assert local_luts.read_local_lut(key) == SWAP
