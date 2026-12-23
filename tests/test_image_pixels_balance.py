"""手动 RAW 白平衡和原照白平衡必须二选一。"""
from contextlib import nullcontext
from types import SimpleNamespace

import numpy as np
import pytest

from app_common.image_pixels import decode_image, linear_to_srgb


def test_camera_or_custom_gains_once(tmp_path, monkeypatch):
    import rawpy

    source = tmp_path / "绿叶.ARW"
    source.touch()
    calls = []
    pixels = np.full((6, 12, 3), 32768, np.uint16)

    def process(**kw):
        calls.append(kw)
        return pixels

    monkeypatch.setattr(rawpy, "imread", lambda stream: nullcontext(SimpleNamespace(postprocess=process)))
    for gains in (None, (2.4, 1, 1.5, 1)):
        result = decode_image(source, raw_white_balance=gains)
        np.testing.assert_array_equal(result.rgb, linear_to_srgb(pixels.astype("f") / 65535))
    assert calls[0]["use_camera_wb"] and "user_wb" not in calls[0]
    assert calls[1] == dict(calls[0], use_camera_wb=False, user_wb=list(gains))
    for invalid in ((1, 1, 1), (0, 1, 1, 1), (1, np.nan, 1, 1)):
        with pytest.raises(ValueError, match="增益"):
            decode_image(source, raw_white_balance=invalid)
    assert len(calls) == 2
