"""PNG 加速不能改变高位深像素，损坏的暂存文件不能发布。"""
from pathlib import Path

import imagecodecs
import numpy as np
import pytest

from app_common import image_export as exporter


@pytest.mark.parametrize("channels", [3, 4])
@pytest.mark.parametrize("fmt,dtype", [("png", np.uint16), ("png8", np.uint8)])
@pytest.mark.parametrize("normalized", [True, False])
def test_png_roundtrip_keeps_all_bits(tmp_path, channels, fmt, dtype, normalized):
    maximum = np.iinfo(dtype).max
    pixels = np.random.default_rng(80).integers(0, maximum+1, (192, 121, channels), dtype=dtype)
    data = pixels.astype(np.float32) / maximum if normalized else pixels
    path = tmp_path / "羽毛.png"
    exporter.write_pixels(path, data[..., :3], data[..., 3] if channels == 4 else None, fmt, b"")
    exporter._verify_png_chunks(path)
    decoded = imagecodecs.png_decode(path.read_bytes())
    assert decoded.dtype == dtype
    np.testing.assert_array_equal(decoded, pixels)


def test_mixed_integer_depths_scale_instead_of_clipping(tmp_path):
    path = tmp_path / "晨光.png"
    rgba = np.array([[[0, 128, 129, 32768], [65535, 65500, 256, 333]]], dtype=np.uint16)
    rgba8 = np.rint(rgba / 257).astype(np.uint8)
    exporter.write_pixels(path, rgba[..., :3], rgba8[..., 3], "png8", b"")
    np.testing.assert_array_equal(imagecodecs.png_decode(path.read_bytes()), rgba8)
    exporter.write_pixels(path, rgba8[..., :3], rgba[..., 3], "png", b"")
    rgba[..., :3] = rgba8[..., :3].astype(np.uint16) * 257
    np.testing.assert_array_equal(imagecodecs.png_decode(path.read_bytes()), rgba)


@pytest.mark.parametrize("damage", ["IDAT", "IEND", "truncated"])
def test_png_crc_failure_prevents_publication(tmp_path, monkeypatch, damage):
    source, target = tmp_path / "白鹭.ARW", tmp_path / "成片.png"
    source.write_bytes(b"raw")
    commands = []

    def corrupt(args, **_):
        commands.append(args)
        if len(commands) != 2:
            return
        path = Path(args[-1])
        data = bytearray(path.read_bytes())
        if damage == "truncated":
            del data[-12:]
        else:
            data[data.index(damage.encode()) + 4] ^= 1
        path.write_bytes(data)

    monkeypatch.setattr(exporter, "_exiftool", corrupt)
    with pytest.raises(ValueError, match="PNG"):
        exporter.export_pixels(source, target, np.zeros((21, 27, 3), "f"), None, "png",
                               prepare_sidecar=lambda p, *_: p.write_bytes(b"<xmp/>"))
    assert len(commands) == 2 and all("-fast" in args and "-fast2" not in args for args in commands)
    assert list(tmp_path.iterdir()) == [source] and source.read_bytes() == b"raw"
