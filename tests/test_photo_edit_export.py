"""Real high-depth exports, baked recipes, metadata and safe publication."""
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import imagecodecs
import numpy as np
import pytest
import tifffile

from app_common import image_export
from app_common.exif_io import get_exiftool_executable_path
from app_common.exif_io.exiftool_runner import run_exiftool_utf8_args
from app_common.exif_io.photo_meta import PhotoMetaDataXMP
from app_common.image_output_paths import ImageOutputOptions, allocate_outputs, output_directory
from app_common.photo_edit.export import export_recipe, CRS
from app_common.photo_edit.model import AdjustmentStep
from app_common.photo_edit.storage import RecipeStore, EDIT_FIELD, BAKED_FIELD


def exiftool(*args):
    result = run_exiftool_utf8_args(get_exiftool_executable_path(),list(args),timeout=30,
                                  capture_output=True,text=True,encoding="utf-8")
    assert result.returncode==0,result.stderr
    return result.stdout


@pytest.fixture
def photo(tmp_path):
    pytest.importorskip("app_common.photo_edit._native")
    path = tmp_path/"中文 原片.tif"
    gradient = np.broadcast_to(np.linspace(6000,30000,1200,dtype=np.uint16)[None,:,None],(8,1200,3)).copy()
    tifffile.imwrite(path,gradient,photometric="rgb",metadata=None)
    exiftool("-overwrite_original","-XMP-crs:Exposure2012=1.2","-Make=SONY",str(path))
    path.with_suffix(".XMP").write_text('''<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" crs:Exposure2012="2">
<dc:title><rdf:Alt><rdf:li xml:lang="x-default">白鹭调色</rdf:li></rdf:Alt></dc:title>
</rdf:Description><rdf:Description rdf:about="https://example.org/other" xmlns:c="urn:custom" c:value="保留"/>
</rdf:RDF></x:xmpmeta>''',encoding="utf-8")
    state = RecipeStore().load(path)
    state.current.recipe.steps.append(AdjustmentStep("invert"))
    state.revision = RecipeStore().save(state)
    return path,state,gradient


def test_batch_export_reads_lut_from_recipe_owner_and_publishes_png8(photo, tmp_path):
    from app_common.photo_edit.assets import asset_path, import_lut

    source, state, pixels = photo
    owner = tmp_path / "配方" / "参考图.tif"
    owner.parent.mkdir()
    owner.touch()
    table = tmp_path / "负片.cube"
    table.write_text("LUT_3D_SIZE 2\n1 1 1\n0 1 1\n1 0 1\n0 0 1\n1 1 0\n0 1 0\n1 0 0\n0 0 0\n")
    ref = import_lut(owner, table)
    state.current.recipe.steps = [AdjustmentStep("colorLookup", dict(asset=ref, builtin="", tetrahedral=True, dither=False))]
    path = Path(export_recipe(state, ImageOutputOptions(format="png"), png_8bit=True, asset_source=owner))
    actual = imagecodecs.png_decode(path.read_bytes())
    assert actual.dtype == np.uint8
    np.testing.assert_allclose(actual, (65535 - pixels) / 257, atol=1)
    assert not asset_path(source, ref).exists()
    assert asset_path(path, ref).read_bytes() == asset_path(owner, ref).read_bytes()
    assert PhotoMetaDataXMP().read_json_field(str(path), BAKED_FIELD)["source"] == str(source.resolve())
    with pytest.raises(ValueError, match="PNG"):
        export_recipe(state, ImageOutputOptions(format="tiff"), png_8bit=True, asset_source=owner)


@pytest.mark.parametrize("format",["tiff","jpeg","png"])
def test_real_export_bakes_once_preserves_chinese_and_originals(photo,format):
    path,state,original = photo
    unchanged = {p:p.read_bytes() for p in (path,path.with_suffix(".XMP"))}
    output = Path(export_recipe(state,ImageOutputOptions(format=format)))
    assert output.parent==path.parent/"edited"
    meta = PhotoMetaDataXMP()
    baked = meta.read_json_field(str(output),BAKED_FIELD)
    assert baked["baked"] and baked["recipe"]==state.current.recipe.to_dict()
    assert baked["sourceFingerprint"]==state.fingerprint
    assert meta.read_json_field(str(output),EDIT_FIELD) is None
    assert RecipeStore().load(output).current.recipe.is_identity()
    tree = ET.parse(output.with_suffix(".xmp"))
    assert not any(n.tag.startswith("{"+CRS+"}") or any(k.startswith("{"+CRS+"}") for k in n.attrib) for n in tree.iter())
    assert "保留" in output.with_suffix(".xmp").read_text("utf-8")
    embedded = json.loads(exiftool("-j","-G1","-n",str(output)))[0]
    assert not any(key.startswith("XMP-") for key in embedded)
    sidecar = json.loads(exiftool("-j","-G1","-n",str(output.with_suffix('.xmp'))))[0]
    assert sidecar["XMP-dc:Title"]=="白鹭调色"
    assert sidecar["XMP-tiff:Orientation"]==1
    if format != "jpeg":
        pixels = tifffile.imread(output) if format=="tiff" else imagecodecs.png_decode(output.read_bytes())
        assert pixels.dtype==np.uint16 and np.unique(pixels[0,:,0]).size>1000
        np.testing.assert_allclose(pixels.astype(float),65535-original,atol=4)
    for p,data in unchanged.items():
        assert p.read_bytes()==data


def test_export_collision_does_not_touch_existing_files(photo):
    path,state,_ = photo
    existing = path.parent/"edited"/"已有.tif"
    existing.parent.mkdir()
    existing.with_suffix(".XMP").write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        export_recipe(state,destination=existing)
    assert existing.with_suffix(".XMP").read_bytes()==b"keep"
    assert not existing.exists()
    first,second = allocate_outputs([path,path],ImageOutputOptions())
    assert first!=second


def test_failed_image_publication_rolls_back_owned_sidecar(photo,monkeypatch):
    path,state,_ = photo
    publish = image_export._publish_new
    def fail_image(staged,target):
        if target.suffix==".tif":
            raise OSError("模拟磁盘失败")
        return publish(staged,target)
    monkeypatch.setattr(image_export,"_publish_new",fail_image)
    with pytest.raises(OSError,match="磁盘"):
        export_recipe(state)
    assert not list((path.parent/"edited").iterdir())


@pytest.mark.parametrize("mode,relative",[("source_subdir","photos/edited"),("source_dir","photos"),
                                         ("sibling_dir","photos_edited"),("fixed","chosen"),("ask","chosen")])
def test_shared_output_modes(tmp_path,mode,relative):
    source = tmp_path/"photos"/"a.ARW"
    options = ImageOutputOptions(output_mode=mode,output_directory=str(tmp_path/"chosen"))
    assert output_directory(source,options)==tmp_path/relative


def test_baked_export_drops_live_look_instructions(photo):
    from app_common.photo_edit.storage import LOOK_FIELD

    path, state, _ = photo
    meta = PhotoMetaDataXMP()
    meta.update_json_field(str(path), LOOK_FIELD, lambda _: {"name": "原片外观"})
    output = export_recipe(state, ImageOutputOptions(format="tiff"))
    assert meta.read_json_field(str(path), LOOK_FIELD) == {"name": "原片外观"}
    assert meta.read_json_field(str(output), LOOK_FIELD) is None
