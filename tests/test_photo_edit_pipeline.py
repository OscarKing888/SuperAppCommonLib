from pathlib import Path
import numpy as np
from PIL import Image
import pytest
import tifffile

from app_common.photo_edit import pipeline
from app_common.photo_edit.cache import ImageCache
from app_common.photo_edit.model import Recipe, AdjustmentStep
from app_common.photo_edit.storage import RecipeStore, EditConflict
from app_common.photo_edit.assets import import_lut, load_asset, copy_recipe_assets
from app_common.image_processing_types import ImageProcessingCancelled


@pytest.fixture
def source(tmp_path):
    path = tmp_path/"中文高位深.tif"
    values = np.linspace(.123,.456,1200,dtype=np.float32)
    image = np.broadcast_to(values[None,:,None],(32,1200,3))
    tifffile.imwrite(path,np.rint(image*65535).astype(np.uint16),photometric="rgb",metadata=None)
    return path


def test_proxy_and_full_keep_high_depth_and_source_identity(source):
    pytest.importorskip("app_common.photo_edit._native")
    state = RecipeStore().load(source)
    cache = ImageCache()
    result = pipeline.render_recipe(state,cache=cache)
    assert result.approximate and result.full_size==(1200,32)
    assert result.rgba.shape[1]==900 and result.source==str(source)
    full = pipeline.render_recipe(state,proxy=False,cache=cache)
    assert not full.approximate
    assert np.unique(full.rgba[0,:,0]).size==1200
    assert full.rgba.dtype==np.float32
    assert np.all(full.rgba[...,3]==1)


def test_proxy_cache_skips_redecode_but_file_change_invalidates(source,monkeypatch):
    state = RecipeStore().load(source)
    cache = ImageCache()
    first,_,_ = pipeline.decode_source(state,proxy=True,cache=cache)
    monkeypatch.setattr(pipeline,"decode_image",lambda *a,**k:pytest.fail("decoded cached input"))
    second,_,_ = pipeline.decode_source(state,proxy=True,cache=cache)
    assert first is second
    source.write_bytes(b"changed")
    with pytest.raises(EditConflict):
        pipeline.decode_source(state,proxy=True,cache=cache)


def test_unverified_denoise_cannot_become_editing_input(source,tmp_path):
    state = RecipeStore().load(source)
    output = tmp_path/"foreign_denoised.tif"
    output.write_bytes(source.read_bytes())
    state.use_denoised(output)
    with pytest.raises(EditConflict,match="来源记录"):
        pipeline.resolve_input(state)


def test_cancelled_decode_never_reads_pixels_and_slot_is_released(source,monkeypatch):
    state = RecipeStore().load(source)
    monkeypatch.setattr(pipeline,"decode_image",lambda *a,**k:pytest.fail("decoded cancelled request"))
    with pytest.raises(ImageProcessingCancelled):
        pipeline.render_recipe(state,cancelled=lambda:True)
    with pipeline.full_resolution_slot():
        pass


def test_memory_limit_does_not_silently_downsample(source,monkeypatch):
    state = RecipeStore().load(source)
    monkeypatch.setattr(pipeline,"available_memory",lambda:1)
    with pytest.raises(MemoryError):
        pipeline.decode_source(state,proxy=False)


def test_cache_is_bounded_persistent_and_disposable(tmp_path):
    cache = ImageCache(tmp_path/"cache",memory_bytes=1024,disk_bytes=4096)
    keys = [cache.key([n]) for n in range(4)]
    for key in keys:
        cache.put(key,np.ones((8,8,4),np.float32),(8,8),persist=True)
    assert len(cache._items)==1
    assert cache._bytes==1024
    second = ImageCache(tmp_path/"cache",memory_bytes=1024)
    assert second.get(keys[-1])[1]==(8,8)
    cache.clear(disk=True)
    assert not list((tmp_path/"cache").glob("*.npz"))


def test_histogram_excludes_transparent_pixels_and_reports_clipping():
    rgba = np.array([[[0,1,.5,1],[1,1,1,0],[.25,.25,.25,.5]]],dtype=np.float32)
    result = pipeline.rgb_histogram(rgba)
    assert result["samples"]==2
    assert result["shadows"]==result["highlights"]==1
    assert all(c.sum()==2 for c in result["channels"])


def test_lut_resource_is_portable_and_missing_or_changed_file_fails(source,tmp_path):
    native = pytest.importorskip("app_common.photo_edit._native")
    import json
    data = json.loads(native.load_lut_json("",b"","cool"))["cube"]
    incoming = tmp_path/"调色.cube"
    incoming.write_text(data,encoding="utf-8")
    reference = import_lut(source,incoming)
    name,contents = load_asset(source,reference)
    assert name.endswith(".cube")
    recipe = Recipe(steps=[AdjustmentStep("colorLookup",dict(asset=reference,builtin="",tetrahedral=True,dither=False))])
    destination = tmp_path/"moved"/source.name
    copy_recipe_assets(source,destination,recipe)
    assert load_asset(destination,reference)[1]==contents
    state = RecipeStore().load(source)
    state.current.recipe = recipe
    cache = ImageCache()
    pipeline.render_recipe(state,cache=cache)
    (source.parent/reference["path"]).write_bytes(b"corrupted")
    with pytest.raises(ValueError,match="已变化"):
        pipeline.render_recipe(state,cache=cache)
def test_denoised_geometry_travels_with_actual_rendered_pixels(source,tmp_path):
    from image_denoise.export import _prepare_sidecar
    output = tmp_path/"denoised"/"verified.tif"
    output.parent.mkdir()
    output.write_bytes(source.read_bytes())
    crop = (.03,.04,.97,.96)
    _prepare_sidecar(source,output.with_suffix(".xmp"),1200,32,camera_crop=crop)
    state = RecipeStore().load(source)
    state.use_denoised(output)
    result = pipeline.render_recipe(state,proxy=True)
    assert result.camera_crop==crop and result.input_path==str(output)


def test_disk_cache_write_failure_keeps_rendering_in_memory(tmp_path,monkeypatch):
    cache = ImageCache(tmp_path/"cache")
    monkeypatch.setattr("app_common.photo_edit.cache.tempfile.mkstemp",lambda **kw:(_ for _ in ()).throw(OSError("full")))
    key = cache.key(["input"])
    pixels = np.ones((8,8,4),np.float32)
    cache.put(key,pixels,(8,8),persist=True)
    assert cache.get(key)[0] is pixels


def test_camera_jpeg_is_oriented_cached_and_shared_with_full_render(tmp_path, monkeypatch):
    from io import BytesIO
    from app_common import thumb_stream

    raw = tmp_path / "原片.ARW"
    raw.write_bytes(b"test raw")
    state = RecipeStore().load(raw)
    cache = ImageCache()
    data = BytesIO()
    orientation = Image.Exif()
    orientation[274] = 6
    Image.new("RGB", (1600, 64), (149, 103, 33)).save(data, "JPEG", exif=orientation)
    reads = []
    monkeypatch.setattr(thumb_stream, "get_raw_preview_jpeg",
                        lambda path: reads.append(path) or data.getvalue())
    def forbidden(*args, **kwargs):
        pytest.fail("内嵌 JPEG 可用时不应探测或解码传感器数据")
    monkeypatch.setattr(pipeline, "probe_image", forbidden)
    monkeypatch.setattr(pipeline, "decode_image", forbidden)
    proxy = pipeline.render_recipe(state, cache=cache)
    full = pipeline.render_recipe(state, proxy=False, cache=cache, histogram=False)
    assert reads == [str(raw)] and full.input_kind == "embedded-jpeg"
    assert proxy.full_size == full.full_size == (64, 1600)
    assert full.rgba.shape == (1600, 64, 4) and full.histogram is None
    assert full.rgba[0, 0, 0] == pytest.approx(149 / 255, abs=.01)
    assert raw.read_bytes() == b"test raw" and not raw.with_suffix(".xmp").exists()


@pytest.mark.parametrize("kind", ["missing", "corrupt", "tiny"])
def test_camera_jpeg_fallback_uses_full_raw(tmp_path, monkeypatch, kind):
    from io import BytesIO
    from app_common import thumb_stream
    from app_common.image_pixels import DecodedImage

    raw = tmp_path / "无预览.NEF"
    raw.touch()
    data = BytesIO()
    Image.new("RGB", (160, 120), "red").save(data, "JPEG")
    jpeg = {"missing": None, "corrupt": b"\xff\xd8broken", "tiny": data.getvalue()}[kind]
    monkeypatch.setattr(thumb_stream, "get_raw_preview_jpeg", lambda _: jpeg)
    monkeypatch.setattr(pipeline, "probe_image", lambda _: (230, 110))
    monkeypatch.setattr(pipeline, "decode_image", lambda *a, **k: DecodedImage(np.ones((110, 230, 3), np.float32)))
    full = pipeline.render_recipe(RecipeStore().load(raw), proxy=False)
    assert full.full_size == (230, 110) and full.input_kind == "raw"
    assert np.all(full.rgba == 1)


def test_large_cached_rgb16_roundtrip_is_lossless(source, monkeypatch):
    state = RecipeStore().load(source)
    cache = ImageCache(memory_bytes=380_000)
    first, size, _ = pipeline.decode_source(state, cache=cache)
    assert 0 < cache._bytes <= cache.memory_bytes < first.nbytes
    monkeypatch.setattr(pipeline, "decode_image", lambda *a, **kw: pytest.fail("不应再次解码"))
    second, _, _ = pipeline.decode_source(state, cache=cache)
    np.testing.assert_array_equal(first, second)
    assert size == (1200, 32) and second.dtype == np.float32


def test_packed_source_preserves_nonopaque_alpha(tmp_path, monkeypatch):
    path = tmp_path / "有透明通道.png"
    pixels = np.random.default_rng(16).integers(0, 256, (90, 170, 4), dtype=np.uint8)
    Image.fromarray(pixels).save(path)
    state = RecipeStore().load(path)
    cache = ImageCache(memory_bytes=pixels.nbytes)
    first, _, _ = pipeline.decode_source(state, cache=cache)
    monkeypatch.setattr(pipeline, "decode_image", lambda *args, **kw: pytest.fail("未命中内存缓存"))
    second, _, _ = pipeline.decode_source(state, cache=cache)
    np.testing.assert_array_equal(first, second)
    np.testing.assert_array_equal(np.rint(second[..., 3] * 255), pixels[..., 3])


def test_curve_preparation_preserves_float_output_and_recipe(source):
    pytest.importorskip("app_common.photo_edit._native")
    from app_common.photo_edit.tone_curve import ToneCurve
    state = RecipeStore().load(source)
    recipe = state.current.recipe
    recipe.camera["exposure"] = .4
    recipe.camera["clarity"] = 7
    recipe.steps = [AdjustmentStep("levels", {"master": dict(in_black=.1, in_white=.8, gamma=.8,
                                                             out_black=0, out_white=1)}),
                    AdjustmentStep("curves", {"master": [dict(input=x, output=y)
                                                         for x, y in ToneCurve().adjust(1, 15).points]}),
                    AdjustmentStep("colorBalance", {"midtones": [3, 5, -1]})]
    before = recipe.to_dict()
    reference = pipeline.render_recipe(state, proxy=False)
    captured = []
    result = pipeline.render_recipe(state, proxy=False, prepare_curve=lambda s, p, px: captured.append((p, px)))
    assert len(captured) == 1 and len(captured[0][0].steps) == 1
    assert captured[0][1].dtype == np.float32 and recipe.to_dict() == before
    assert result.recipe_signature == reference.recipe_signature
    np.testing.assert_array_equal(result.rgba, reference.rgba)
