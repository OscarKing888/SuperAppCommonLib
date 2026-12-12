"""Runs against the real compiled backend; never downloads/builds during pytest."""
import json
import numpy as np
import pytest

native = pytest.importorskip("app_common.photo_edit._native")
from app_common.photo_edit.catalog import ADJUSTMENT_TITLES, ADJUSTMENT_VARIANTS, adjustment_defaults, camera_defaults
from app_common.photo_edit.model import Recipe, AdjustmentStep
from app_common.photo_edit.native import render_pixels, import_settings, export_settings


def pixels():
    image = np.random.default_rng(123).uniform(.1,.9,(32,48,4)).astype(np.float32)
    return image


def test_python_defaults_match_pinned_upstream():
    info = json.loads(native.info_json())
    camera = info["cameraRaw"]
    camera.pop("pixelScale")
    camera.pop("encodingGamma")
    assert camera == camera_defaults()
    prototypes = {next(iter(v)):next(iter(v.values())) for v in info["adjustments"] if isinstance(v,dict)}
    for kind in ADJUSTMENT_TITLES:
        if kind in ("colorLookup","invert"):
            continue
        def same(actual,expected):
            if isinstance(expected,dict):
                assert actual.keys() == expected.keys()
                for key in expected: same(actual[key],expected[key])
            elif isinstance(expected,list):
                assert len(actual)==len(expected)
                for a,b in zip(actual,expected): same(a,b)
            elif isinstance(expected,(float,int)) and not isinstance(expected,bool):
                assert actual == pytest.approx(expected,abs=1e-7)
            else:
                assert actual == expected
        same(prototypes[ADJUSTMENT_VARIANTS[kind]],adjustment_defaults(kind))


def test_identity_is_exact_and_does_not_mutate_input():
    image = pixels()
    before = image.copy()
    result = render_pixels(image,Recipe())
    np.testing.assert_array_equal(result,image)
    np.testing.assert_array_equal(image,before)
    assert result.dtype == np.float32
    assert not np.shares_memory(result,image)


@pytest.mark.parametrize("kind",ADJUSTMENT_TITLES)
def test_all_sixteen_adjustments_render_and_keep_alpha(kind):
    image = pixels()
    params = adjustment_defaults(kind)
    if kind == "colorLookup":
        params["builtin"] = "tealOrange"
    recipe = Recipe(steps=[AdjustmentStep(kind,params)])
    result = render_pixels(image,recipe)
    assert np.isfinite(result).all()
    assert result.min() >= 0 and result.max() <= 1
    np.testing.assert_array_equal(result[...,3],image[...,3])


def test_camera_exposure_direction_and_step_order():
    image = pixels()
    recipe = Recipe()
    recipe.camera["exposure"] = 1
    result = render_pixels(image,recipe)
    assert result[...,:3].mean() > image[...,:3].mean()
    recipe.steps = [AdjustmentStep("exposure",dict(exposure=1,offset=0,gamma=1)),AdjustmentStep("invert",{})]
    a = render_pixels(image,recipe)
    recipe.steps.reverse()
    b = render_pixels(image,recipe)
    assert np.max(np.abs(a-b)) > .1


def test_xmp_settings_roundtrip_and_reports_unsupported_fields():
    camera = camera_defaults()
    camera["exposure"] = 1.25
    camera["hslHue"][0] = 20
    output = export_settings(camera)
    restored = import_settings(camera_defaults(),output)
    assert restored["cameraRaw"]["exposure"] == 1.25
    assert restored["cameraRaw"]["hslHue"][0] == 20
    modified = output.replace(b"crs:Exposure2012=",b'crs:Temperature="5600" crs:Exposure2012=')
    assert "Temperature" in import_settings(camera_defaults(),modified)["ignored"]


@pytest.mark.parametrize("mutation",["nan","shape","noncontiguous","range"])
def test_native_rejects_invalid_pixels_without_panicking(mutation):
    image = pixels()
    if mutation == "nan": image[0,0,0] = np.nan
    elif mutation == "shape": image = image[...,:3].copy()
    elif mutation == "noncontiguous": image = image[:,::2]
    else: image[0,0,0] = 2
    with pytest.raises((ValueError,RuntimeError)):
        native.render(image,"{}","[]")
def test_native_stage_checkpoints_cancel_without_modifying_input():
    import numpy as np
    import pytest
    from app_common.photo_edit.native import render_pixels
    from app_common.photo_edit.model import Recipe,AdjustmentStep
    from app_common.image_processing_types import ImageProcessingCancelled
    pytest.importorskip("app_common.photo_edit._native")
    pixels = np.full((32,48,4),.5,np.float32)
    before = pixels.copy()
    checkpoints = []
    def cancelled():
        checkpoints.append(1)
        return len(checkpoints)>=3
    with pytest.raises(ImageProcessingCancelled):
        render_pixels(pixels,Recipe(steps=[AdjustmentStep("invert")]),cancelled=cancelled)
    assert len(checkpoints)==3
    np.testing.assert_array_equal(pixels,before)


def test_parallel_color_bands_match_one_native_pass_including_alpha_and_dither(monkeypatch):
    import app_common.photo_edit.native as adapter
    from app_common.photo_edit.model import canonical_json
    monkeypatch.setattr(adapter.os, "cpu_count", lambda: 8)
    recipe = Recipe(steps=[AdjustmentStep("curves", {"master": [{"input": 0, "output": .1},
                                                               {"input": 1, "output": .9}]}),
                           AdjustmentStep("colorBalance", {"shadows": [-9, 2, 3]}),
                           AdjustmentStep("gradientMap", {"dither": True})]).validated()
    image = np.random.default_rng(2).random((2000, 2001, 4), dtype=np.float32)
    image[:, ::20, 3] = 0
    reference = native.render(image, canonical_json(recipe.camera), canonical_json(adapter.native_steps(recipe)))
    np.testing.assert_array_equal(render_pixels(image, recipe), reference)


def test_builtin_table_from_full_render_is_reused_on_first_drag_and_matches_the_native_step():
    import app_common.photo_edit.native as adapter
    from app_common.photo_edit.model import canonical_json
    image = pixels()
    recipe = Recipe(steps=[AdjustmentStep("curves"), AdjustmentStep("colorLookup", {"builtin": "bird_n"})])
    render_pixels(image, recipe)
    hits = adapter._builtin_lookup_json.cache_info().hits
    recipe.steps[0].params["master"] = [{"input": 0, "output": .1}, {"input": 1, "output": 1}]
    actual = render_pixels(image, recipe, lookup_cache={})
    assert adapter._builtin_lookup_json.cache_info().hits == hits + 1
    validated = recipe.validated()
    expected = native.render(image, canonical_json(validated.camera), canonical_json(adapter.native_steps(validated)))
    np.testing.assert_array_equal(actual, expected)


def test_drag_reuses_only_the_unchanged_lookup_within_one_gesture():
    asset = {"path": "中文.cube", "sha256": "0" * 64}
    cube = b"LUT_3D_SIZE 2\n0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n"
    recipe = Recipe(steps=[AdjustmentStep("curves"), AdjustmentStep("colorLookup", {"asset": asset}),
                           AdjustmentStep("invert")])
    reads, cache = [], {}
    image = pixels()
    def read(ref):
        reads.append(ref)
        return "中文.cube", cube
    for offset in (.2, .4, .1):
        recipe.steps[0].params["master"] = [{"input": 0, "output": offset}, {"input": 1, "output": 1}]
        actual = render_pixels(image, recipe, asset_loader=read, lookup_cache=cache)
        expected = render_pixels(image, recipe, asset_loader=lambda ref: ("中文.cube", cube))
        np.testing.assert_array_equal(actual, expected)
    assert reads == [asset]
    recipe.steps[1].params["dither"] = True
    render_pixels(image, recipe, asset_loader=read, lookup_cache=cache)
    assert reads == [asset, asset]
