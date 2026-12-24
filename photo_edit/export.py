"""Recipe export produces baked pixels and an inactive provenance snapshot."""
from __future__ import annotations

from pathlib import Path
from functools import partial
import xml.etree.ElementTree as ET
import numpy as np

from app_common.exif_io.photo_meta import PhotoMetaDataXMP
from app_common.exif_io.export_xmp import read_export_xmp
from app_common.exif_io.xmp_sidecar import _photo_descriptions
from app_common.image_export import export_pixels, copy_output_metadata
from app_common.image_output_paths import ImageOutputOptions, allocate_outputs, validate_output_options
from app_common.image_processing_types import check_cancelled
from .assets import copy_recipe_assets
from .model import canonical_json
from .pipeline import render_recipe, resolve_input_geometry
from .storage import EDIT_FIELD, BAKED_FIELD, LOOK_FIELD, PhotoEditState

NS = "https://superbirdtools.local/xmp/superpicky/1.0/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
TIFF = "http://ns.adobe.com/tiff/1.0/"
EXIF = "http://ns.adobe.com/exif/1.0/"
XMP = "http://ns.adobe.com/xap/1.0/"
CRS = "http://ns.adobe.com/camera-raw-settings/1.0/"


def _prepare(state, staged, width, height, camera_crop=None, *, input_kind="", developed=None):
    metadata = PhotoMetaDataXMP()
    source_sidecar = metadata.sidecar_path_for(state.source)
    tree = ET.ElementTree(ET.fromstring(read_export_xmp(Path(state.source))))
    metadata._hydrate_report_db_fields_if_needed(state.source, tree)
    descriptions = _photo_descriptions(tree.getroot(),state.source,sidecar_path=str(source_sidecar))
    if not descriptions:
        raise ValueError("源 XMP 没有匹配照片的描述，未导出不完整元数据")
    # An exported image already includes the processing. Do not copy live edit
    # instructions to a new photo and apply them for a second time on reopen.
    for description in descriptions:
        for key in list(description.attrib):
            if key.startswith("{"+CRS+"}"):
                del description.attrib[key]
        for node in list(description):
            if node.tag.startswith("{"+CRS+"}"):
                description.remove(node)
        description.set("{"+RDF+"}about","")
    for key in (f"{{{NS}}}{EDIT_FIELD}", f"{{{NS}}}{LOOK_FIELD}", f"{{{XMP}}}Thumbnails",
                f"{{{TIFF}}}BitsPerSample", f"{{{TIFF}}}Compression"):
        metadata._remove_property(descriptions,key)
    input_record = state.current.to_dict()
    recipe = input_record.pop("recipe")
    if developed is not None:
        input_record = dict(mode="camera-raw", **developed.provenance)
    elif input_kind in ("embedded-jpeg", "raw"):
        input_record["pixels"] = input_kind
    snapshot = dict(schema=1,baked=True,source=str(Path(state.source).resolve()),sourceFingerprint=state.fingerprint,
                    input=input_record,recipe=recipe,cameraCrop=camera_crop)
    for uri,key,value in ((NS,BAKED_FIELD,canonical_json(snapshot)),(TIFF,"Orientation",1),
                          (TIFF,"ImageWidth",width),(TIFF,"ImageLength",height),
                          (EXIF,"PixelXDimension",width),(EXIF,"PixelYDimension",height),
                          (EXIF,"ColorSpace",1),(XMP,"CreatorTool","SuperViewer photo edit / PhotoCraft")):
        metadata._replace_text_node(descriptions,f"{{{uri}}}{key}",str(value))
    tree.write(staged,encoding="utf-8",xml_declaration=True)


def export_recipe(state: PhotoEditState, options: ImageOutputOptions | None = None, *, destination=None,
                  cache=None, cancelled=None, developed=None, asset_source=None, png_8bit=False):
    state = PhotoEditState.from_dict(state.source,state.to_dict())
    options = options or ImageOutputOptions()
    validate_output_options(options)
    path = Path(destination or allocate_outputs([state.source],options)[0])
    allowed = {"tiff":{ ".tif",".tiff"},"jpeg":{ ".jpg",".jpeg"},"png":{ ".png"}}
    if options.format not in allowed or path.suffix.lower() not in allowed[options.format]:
        raise ValueError("成片扩展名与所选输出格式不匹配")
    if png_8bit and options.format != "png":
        raise ValueError("只有 PNG 支持选择 8 位输出")
    # 跨目录批量导出时，LUT 相对于配方所在照片解析，只随成片发布。
    asset_source = asset_source or state.source
    result = render_recipe(state,proxy=False,cache=cache,cancelled=cancelled,developed=developed,
                           histogram=False,asset_source=asset_source)
    check_cancelled(cancelled)
    copy_recipe_assets(asset_source,path,state.current.recipe)
    alpha = result.rgba[...,3]
    if np.all(alpha==1):
        alpha = None
    export_pixels(state.source,path,result.rgba[...,:3],alpha,"png8" if png_8bit else options.format,
                  prepare_sidecar=lambda staged,w,h:_prepare(state,staged,w,h,result.camera_crop,
                                                            input_kind=result.input_kind,developed=developed),
                  cancelled=cancelled,validate_source=lambda:resolve_input_geometry(state,developed),
                  metadata_writer=partial(copy_output_metadata,strip_edit_settings=True))
    return str(path)
