# -*- coding: utf-8 -*-
"""
EXIF 读取：全量 exiftool（-j -G1 -n -a -u）与 Pillow 回退。
供模板/预览/CLI 等需要完整 EXIF 的调用方使用；文件列表等可用 writer.read_batch_metadata（限定标签）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

from PIL import ExifTags, Image

from app_common.exif_io.exiftool_runner import run_exiftool
from app_common.exif_io.exiftool_path import get_exiftool_executable_path

try:
    _PIL_IFD_ENUM = ExifTags.IFD
except Exception:
    _PIL_IFD_ENUM = None

_EXIF_IFD_TAG_ID = int(getattr(_PIL_IFD_ENUM, "Exif", 34665))
_GPS_IFD_TAG_ID = int(getattr(_PIL_IFD_ENUM, "GPSInfo", 34853))
_INTEROP_IFD_TAG_ID = int(getattr(_PIL_IFD_ENUM, "Interop", 40965))


def _ratio_to_float(value: Any) -> float:
    if isinstance(value, tuple) and len(value) == 2:
        num, den = value[0], value[1]
        if den == 0:
            return 0.0
        return float(num) / float(den)
    num = getattr(value, "numerator", None)
    den = getattr(value, "denominator", None)
    if num is not None and den not in (None, 0):
        return float(num) / float(den)
    return float(value)


def _dms_to_degree(values: Any, ref: str | None) -> float | None:
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        return None
    try:
        d = _ratio_to_float(values[0])
        m = _ratio_to_float(values[1])
        s = _ratio_to_float(values[2])
    except Exception:
        return None
    degree = d + (m / 60.0) + (s / 3600.0)
    if ref and ref.upper() in {"S", "W"}:
        degree = -degree
    return degree


def _tag_name(tag_id: Any) -> str:
    try:
        return str(ExifTags.TAGS.get(int(tag_id), str(tag_id)))
    except Exception:
        return str(tag_id)


def _load_ifd(exif, ifd_tag_id: int) -> dict | None:
    getter = getattr(exif, "get_ifd", None)
    if not callable(getter):
        return None
    try:
        data = getter(ifd_tag_id)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _merge_ifd_tags(metadata: dict[str, Any], ifd_map: dict[Any, Any], *, skip_names: set[str] | None = None) -> None:
    skip_names = skip_names or set()
    for tag_id, value in ifd_map.items():
        name = _tag_name(tag_id)
        if not name or name in skip_names:
            continue
        metadata[name] = value


def _merge_gps_ifd(metadata: dict[str, Any], gps_ifd: dict[Any, Any]) -> None:
    gps_info = {ExifTags.GPSTAGS.get(k, str(k)): v for k, v in gps_ifd.items()}
    metadata["GPSInfo"] = gps_info
    lat = _dms_to_degree(gps_info.get("GPSLatitude"), gps_info.get("GPSLatitudeRef"))
    lon = _dms_to_degree(gps_info.get("GPSLongitude"), gps_info.get("GPSLongitudeRef"))
    if lat is not None:
        metadata["GPSLatitude"] = lat
    if lon is not None:
        metadata["GPSLongitude"] = lon


def _xmp_rows_to_flat_dict(path: Path, xmp_rows: list[tuple[str, str, str]]) -> dict[str, Any]:
    rec: dict[str, Any] = {"SourceFile": str(path)}
    for group, name, value in xmp_rows:
        rec[f"{group}:{name}"] = value
    return rec


def _overlay_xmp_aliases(merged: dict[str, Any]) -> None:
    """
    将 XMP 常见字段同步到规范键名，便于 normalize 与 GUI/CLI 复用。
    XMP 存在时优先覆盖同语义字段；缺失字段仍保留内嵌 EXIF 结果。
    """
    if not isinstance(merged, dict):
        return

    def first(*keys: str) -> Any | None:
        for key in keys:
            if key in merged and merged.get(key) is not None:
                return merged.get(key)
        return None

    def set_from_xmp(target: str, *xmp_keys: str) -> None:
        value = first(*xmp_keys)
        if value is not None:
            merged[target] = value

    set_from_xmp("Make", "XMP-tiff:Make")
    set_from_xmp("Model", "XMP-tiff:Model")
    set_from_xmp("DateTimeOriginal", "XMP-exif:DateTimeOriginal")
    set_from_xmp("CreateDate", "XMP-xmp:CreateDate", "XMP-exif:DateTimeDigitized")
    set_from_xmp("FNumber", "XMP-exif:FNumber")
    set_from_xmp("ExposureTime", "XMP-exif:ExposureTime")
    set_from_xmp("FocalLength", "XMP-exif:FocalLength")
    set_from_xmp("FocalLengthIn35mmFormat", "XMP-exif:FocalLengthIn35mmFormat")
    set_from_xmp("PhotographicSensitivity", "XMP-exif:PhotographicSensitivity", "XMP-exif:ISOSpeedRatings")

    iso_val = first("XMP-exif:ISOSpeedRatings", "XMP-exif:PhotographicSensitivity")
    if iso_val is not None:
        merged["ISO"] = iso_val

    lens_val = first("XMP-aux:LensModel", "XMP-aux:Lens", "XMP-exifEX:LensModel")
    if lens_val is not None:
        merged["LensModel"] = lens_val
        merged["Lens"] = lens_val

    title_val = first("XMP-dc:Title", "XMP-dc:title")
    if title_val is not None:
        merged["XMP-dc:Title"] = title_val
        merged["XMP:Title"] = title_val
        merged["Title"] = title_val
    desc_val = first("XMP-dc:Description", "XMP-dc:description")
    if desc_val is not None:
        merged["XMP-dc:Description"] = desc_val
        merged["XMP:Description"] = desc_val
        merged["Description"] = desc_val

    country_val = first("XMP:Country", "XMP-photoshop:Country", "XMP-photoshop:Country-PrimaryLocationName")
    if country_val is not None:
        merged["XMP:Country"] = country_val


def _overlay_generic_aliases(merged: dict[str, Any]) -> None:
    """通用兜底别名：兼容 Pillow/不同相机的 EXIF 键名差异。"""
    if not isinstance(merged, dict):
        return

    def first(*keys: str) -> Any | None:
        for key in keys:
            if merged.get(key) not in (None, "", " "):
                return merged.get(key)
        return None

    # exiftool 分组键（IFD0:/ExifIFD:/Composite:/XMP-*）→ 常用裸键，降低不同读取路径差异。
    common_key_map: dict[str, tuple[str, ...]] = {
        "Make": ("IFD0:Make", "EXIF:Make", "XMP-tiff:Make"),
        "Model": ("IFD0:Model", "EXIF:Model", "XMP-tiff:Model"),
        "DateTimeOriginal": ("ExifIFD:DateTimeOriginal", "EXIF:DateTimeOriginal", "XMP-exif:DateTimeOriginal"),
        "CreateDate": ("ExifIFD:CreateDate", "EXIF:CreateDate", "XMP-xmp:CreateDate", "XMP-exif:DateTimeDigitized"),
        "FNumber": ("ExifIFD:FNumber", "EXIF:FNumber", "Composite:Aperture", "XMP-exif:FNumber"),
        "Aperture": ("Composite:Aperture",),
        "ExposureTime": ("ExifIFD:ExposureTime", "EXIF:ExposureTime", "Composite:ShutterSpeed", "XMP-exif:ExposureTime"),
        "ShutterSpeed": ("Composite:ShutterSpeed",),
        "ISO": ("ExifIFD:ISO", "EXIF:ISO", "XMP-exif:PhotographicSensitivity", "XMP-exif:ISOSpeedRatings"),
        "PhotographicSensitivity": ("ExifIFD:PhotographicSensitivity", "EXIF:PhotographicSensitivity", "XMP-exif:PhotographicSensitivity"),
        "ISOSpeedRatings": ("ExifIFD:ISOSpeedRatings", "EXIF:ISOSpeedRatings", "XMP-exif:ISOSpeedRatings"),
        "FocalLength": ("ExifIFD:FocalLength", "EXIF:FocalLength", "Composite:FocalLength", "XMP-exif:FocalLength"),
        "FocalLengthIn35mmFormat": ("ExifIFD:FocalLengthIn35mmFormat", "EXIF:FocalLengthIn35mmFormat", "Composite:FocalLength35efl", "XMP-exif:FocalLengthIn35mmFormat"),
        "FocalLength35efl": ("Composite:FocalLength35efl",),
        "LensModel": ("ExifIFD:LensModel", "EXIF:LensModel", "Composite:LensModel", "XMP-aux:LensModel", "XMP-aux:Lens", "XMP-exifEX:LensModel"),
        "Lens": ("Composite:Lens", "XMP-aux:Lens", "XMP:Lens"),
        "LensID": ("Composite:LensID", "ExifIFD:LensID", "EXIF:LensID"),
        "GPSLatitude": ("Composite:GPSLatitude", "XMP-exif:GPSLatitude"),
        "GPSLongitude": ("Composite:GPSLongitude", "XMP-exif:GPSLongitude"),
    }
    for target, candidates in common_key_map.items():
        if target in merged and merged[target] is not None:
            continue
        value = first(*candidates)
        if value not in (None, "", " "):
            merged[target] = value

    if "ISO" not in merged or merged["ISO"] is None:
        iso_fallback = merged.get("PhotographicSensitivity")
        if iso_fallback in (None, "", " "):
            iso_fallback = merged.get("ISOSpeedRatings")
        if iso_fallback not in (None, "", " "):
            merged["ISO"] = iso_fallback
    if "LensModel" not in merged or merged["LensModel"] is None:
        lens_fallback = merged.get("Lens")
        if lens_fallback not in (None, "", " "):
            merged["LensModel"] = lens_fallback


def extract_pillow_metadata(path: Path | str) -> dict[str, Any]:
    """使用 Pillow 读取 EXIF，返回平坦字典（键为 tag 名，与 normalize 兼容）。"""
    path = Path(path)
    metadata: dict[str, Any] = {"SourceFile": str(path), "_metadata_read_ok": False}
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            if not exif:
                metadata["_metadata_read_ok"] = True
                return metadata
            for tag_id, value in exif.items():
                tag = ExifTags.TAGS.get(tag_id, str(tag_id))
                if tag not in {"GPSInfo", "ExifOffset", "InteropOffset"}:
                    metadata[tag] = value
                    continue
                if not isinstance(value, dict):
                    continue
                _merge_gps_ifd(metadata, value)

            # Pillow 的 image.getexif() 顶层通常只有 ExifOffset 指针；
            # 光圈/快门/ISO/焦距/镜头型号常在 ExifIFD，需显式展开。
            exif_ifd = _load_ifd(exif, _EXIF_IFD_TAG_ID)
            if exif_ifd:
                _merge_ifd_tags(metadata, exif_ifd)

            gps_ifd = _load_ifd(exif, _GPS_IFD_TAG_ID)
            if gps_ifd:
                _merge_gps_ifd(metadata, gps_ifd)

            interop_ifd = _load_ifd(exif, _INTEROP_IFD_TAG_ID)
            if interop_ifd:
                _merge_ifd_tags(metadata, interop_ifd)
            metadata["_metadata_read_ok"] = True
    except Exception:
        pass
    return metadata


def _chunked(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _batch_read_exiftool_full(
    et_path: str,
    paths: list[Path],
    chunk_size: int = 128,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """全量读取：exiftool -j -G1 -n -a -u -api largefilesupport=1，返回 {normpath: rec}。"""
    result: dict[str, dict[str, Any]] = {}
    for chunk in _chunked(paths, chunk_size):
        if cancelled is not None and cancelled():
            break
        cmd = [
            "-j",
            "-G1",
            "-n",
            "-a",
            "-u",
            "-charset",
            "filename=UTF8",
            "-api",
            "largefilesupport=1",
            *[os.path.normpath(str(p)) for p in chunk],
        ]
        try:
            cp = run_exiftool(
                et_path,
                cmd,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except (FileNotFoundError, OSError):
            break
        if cp.returncode != 0 or not (cp.stdout or "").strip():
            continue
        try:
            payload = json.loads(cp.stdout)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, list):
            continue
        for item in payload:
            if not isinstance(item, dict):
                continue
            src = item.get("SourceFile")
            if not src:
                continue
            norm = os.path.normpath(src)
            item["_metadata_read_ok"] = not any(
                key == "Error" or key.endswith(":Error") for key in item
            )
            result[norm] = item
    return result


def extract_many(
    paths: list[Path],
    mode: str = "auto",
    chunk_size: int = 128,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> dict[Path, dict[str, Any]]:
    """
    批量读取完整 EXIF（exiftool 全量 + Pillow 回退）。

    paths: 文件路径列表（Path 或可转为 Path 的对象）。
    mode: "auto" | "on" | "off"。auto=exiftool 可用则用，否则 Pillow；on=必须 exiftool；off=仅 Pillow。
    chunk_size: exiftool 单次调用的文件数上限。

    返回 dict[Path, dict]，键为 path.resolve(strict=False)，值与 normalize 等兼容（-G1 风格或 Pillow 键名）。
    """
    mode = mode.lower()
    if mode not in ("auto", "on", "off"):
        raise ValueError(f"invalid mode: {mode!r}")
    resolved_list: list[Path] = []
    for p in paths:
        try:
            res = Path(p).resolve(strict=False)
            if res not in resolved_list:
                resolved_list.append(res)
        except Exception:
            continue
    if not resolved_list or (cancelled is not None and cancelled()):
        return {}

    et_path = get_exiftool_executable_path()
    use_exiftool = (mode in ("auto", "on") and bool(et_path))
    if mode == "on" and not et_path:
        raise RuntimeError("ExifTool is required but not found (exif_io path or PATH).")

    out: dict[Path, dict[str, Any]] = {}

    if use_exiftool:
        raw = _batch_read_exiftool_full(
            et_path, resolved_list, chunk_size=chunk_size, cancelled=cancelled,
        )
        for p in resolved_list:
            if cancelled is not None and cancelled():
                break
            norm = os.path.normpath(str(p))
            if norm in raw and raw[norm].get("_metadata_read_ok") is not False:
                out[p] = raw[norm]
            else:
                out[p] = extract_pillow_metadata(p)
    else:
        for p in resolved_list:
            if cancelled is not None and cancelled():
                break
            out[p] = extract_pillow_metadata(p)

    return out


def extract_many_with_xmp_priority(
    paths: list[Path],
    mode: str = "auto",
    chunk_size: int = 128,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> dict[Path, dict[str, Any]]:
    """
    批量读取元数据：先读内嵌 EXIF（exiftool/Pillow），再用 sidecar XMP 覆盖同语义字段。
    返回键为 path.resolve(strict=False) 的字典，适合 GUI/CLI 直接喂给 normalize。
    """
    profile = "full-pillow" if mode.lower() == "off" else "full"
    return read_full_metadata_snapshot(
        paths,
        lambda missing: extract_many(missing, mode=mode, chunk_size=chunk_size, cancelled=cancelled),
        profile=profile,
        cancelled=cancelled,
    )


def read_full_metadata_snapshot(paths, source_reader, *, profile="full", cancelled=None):
    """Read a complete, fingerprint-validated snapshot through the local store.

    This is a worker API. Browser field subsets never satisfy this profile, and
    a source read racing an accepted edit cannot replace the newer revision.
    """
    from app_common.exif_io.metadata_store import get_store
    from app_common.exif_io.xmp_sidecar import XmpReadBatch, read_xmp_sidecar

    resolved = list(dict.fromkeys(Path(path).resolve(strict=False) for path in paths))
    names = [os.path.normpath(str(path)) for path in resolved]
    if not names or (cancelled is not None and cancelled()):
        return {}
    store = get_store()
    sample = XmpReadBatch()
    signatures = full_metadata_signatures(names, profile, sample=sample)
    if cancelled is not None and cancelled():
        return {}
    try:
        cached = {path: record for path, record in
                  store.read_many(names, profile=profile, signatures=signatures).items()
                  if record.get("_metadata_read_ok") is True and _metadata_read_succeeded(record)}
        # 仅后续需要写入的条目才需要版本屏障。整批命中时无需再往返数据库。
        missing = [path for path, name in zip(resolved, names) if name not in cached]
        expected = store.revisions(missing, signatures=signatures) if missing else {}
    except Exception:
        # A rebuildable read cache failure must not hide source metadata.
        store, cached, expected, missing = None, {}, {}, resolved
    out = {path: dict(cached[name]) for path, name in zip(resolved, names) if name in cached}
    if not missing or (cancelled is not None and cancelled()):
        return out
    base_map = dict(source_reader(missing) or {})
    for path in missing:
        base_map.setdefault(path, {"SourceFile": str(path), "_metadata_read_ok": False})

    fresh = {}
    failed = []
    for resolved_path, base_rec in base_map.items():
        if cancelled is not None and cancelled():
            break
        merged = dict(base_rec or {})
        read_ok = _metadata_read_succeeded(merged)
        merged.setdefault("SourceFile", str(resolved_path))
        # 已在批量查找时排除了没有侧车的路径，不能再为每一张无侧车的照片扫描整个目录。
        try:
            xmp_rows = read_xmp_sidecar(str(resolved_path), sample=sample)
        except Exception:
            xmp_rows = []
            read_ok = False
        if xmp_rows:
            sidecar = _xmp_rows_to_flat_dict(resolved_path, xmp_rows)
            _overlay_xmp_aliases(sidecar)
            merged.update(sidecar)
        _overlay_generic_aliases(merged)
        merged["_metadata_read_ok"] = read_ok
        merged["_metadata_complete"] = read_ok
        out[resolved_path] = merged
        norm_path = os.path.normpath(str(resolved_path))
        if read_ok:
            fresh[norm_path] = merged
        else:
            failed.append(norm_path)
    if cancelled is not None and cancelled():
        return out
    after = full_metadata_signatures(list(fresh), profile)
    stable = {path: record for path, record in fresh.items()
              if path in signatures and signatures[path] == after.get(path)}
    if stable and store is not None:
        try:
            store.remember_many(stable, profile=profile, signatures=signatures,
                                expected_revisions=expected).result()
            latest = store.read_many(list(stable), profile=profile, signatures=signatures)
            for path in stable:
                if path in latest:
                    out[Path(path)] = latest[path]
                elif store.current_revision(path) > expected.get(path, 0):
                    # The accepted edit may have synced while this older read was
                    # running. Never return the pre-edit source snapshot to Qt.
                    current = store.read_many([path], profile=profile).get(path) or store.peek(path)
                    if current:
                        out[Path(path)].update(current)
        except Exception:
            pass
    # A changed source/sidecar cannot be cached, but its provisional display
    # must still include accepted edits. In particular, synchronization can
    # change the fingerprint after XML was read and consume the pending patch.
    for path in fresh.keys() - stable.keys():
        record = out[Path(path)]
        if store is not None:
            try:
                if store.current_revision(path) > expected.get(path, 0):
                    current = store.read_many([path], profile=profile).get(path) or store.peek(path)
                    if current:
                        record.update(current)
                pending = store.pending_edits(path)
                if pending:
                    from .metadata_store import apply_fields, resource_key
                    record = apply_fields(record, pending["fields"], pending["subject_states"])
                    record["_metadata_revision"] = pending["revision"]
                    record["_metadata_resource"] = resource_key(path)
            except Exception:
                pass
        # Do not label a mixture of two file versions as a complete snapshot.
        record.update(_metadata_read_ok=False, _metadata_complete=False, _metadata_refresh_failed=True)
        out[Path(path)] = record
    if failed and store is not None:
        try:
            # A transient ExifTool/Pillow failure cannot erase an earlier full
            # snapshot or publish a placeholder that permanently suppresses retry.
            previous = store.read_many(failed, profile=profile)
            for path in failed:
                record = previous.get(path)
                if _metadata_read_succeeded(record):
                    record = dict(record, _metadata_refresh_failed=True)
                    if record.get("_metadata_read_ok") is not True:
                        # Legacy rows may contain XMP fields despite a failed
                        # source read. They remain useful as provisional values,
                        # but need one successful revalidation after upgrading.
                        record.update(_metadata_read_ok=False, _metadata_complete=False)
                    out[Path(path)] = record
                else:
                    # Accepted edits remain readable even when there has never
                    # been a successful full source read. Keep the incomplete
                    # status so this temporary result cannot suppress retries.
                    pending = store.pending_edits(path)
                    if pending:
                        from .metadata_store import apply_fields, resource_key
                        record = apply_fields(out[Path(path)], pending["fields"], pending["subject_states"])
                        record["_metadata_revision"] = pending["revision"]
                        record["_metadata_resource"] = resource_key(path)
                        out[Path(path)] = record
        except Exception:
            pass
    return out


def _metadata_read_succeeded(record):
    """Keep successful empty EXIF separate from failed/unknown placeholders."""
    if not isinstance(record, dict) or record.get("_metadata_complete") is False:
        return False
    if record.get("_metadata_read_ok") is not None:
        return record["_metadata_read_ok"] is True
    if any(key == "Error" or str(key).endswith(":Error") for key in record):
        return False
    # Compatibility for injected/provider readers that return real metadata but
    # predate the explicit status. SourceFile alone never proves a source read.
    return any(key != "SourceFile" and not str(key).startswith("_metadata_")
               for key in record)


def full_metadata_signatures(paths, profile="full", *, sample=None):
    """Source/sidecar validation for complete snapshots, without Qt imports."""
    from .metadata_sqlite import file_stamp, sidecar_stamp
    from .xmp_sidecar import find_xmp_sidecars
    from .metadata_store import get_store

    # Only the worker's actual validation may resolve source-volume aliases.
    # SQLite first-paint reads remain independent of filesystem availability.
    paths = tuple(paths)
    get_store().prepare_paths(paths, refresh=True)
    sidecars = find_xmp_sidecars(paths)
    if sample is not None:
        sample.sidecars = sidecars
    stamps = sample.stamps if sample is not None else {}
    result = {}
    for path in paths:
        norm = os.path.normpath(str(path))
        source = file_stamp(norm)
        if source is None:
            continue
        sidecar = sidecars.get(norm)
        if sidecar and sidecar not in stamps:
            stamps[sidecar] = sidecar_stamp(sidecar, packets=sample.packets if sample is not None else None)
        stamp = stamps.get(sidecar)
        if sidecar and stamp is None:
            continue
        result[norm] = (source, (os.path.normcase(os.path.abspath(sidecar)), stamp)
                        if sidecar else None, profile)
        if sidecar and profile in ("full", "full-pillow", "full-display"):
            # 旧完整快照可能把 XML 读取失败当成空数据。只重新核验带侧车的完整快照。
            result[norm] += ("xmp-checked-v1",)
    return result


def extract_metadata_with_xmp_priority(path: Path | str, mode: str = "auto") -> dict[str, Any]:
    """
    读取单文件元数据：内嵌 EXIF 为底，sidecar XMP 存在时优先覆盖同名语义字段。

    说明：
    - XMP 常用于标题、评分、挑片状态，也可能包含 exif:/tiff:/aux: 拍摄参数；
    - sidecar 不一定包含完整拍摄参数，因此以“覆盖”而不是“完全替代”策略更稳妥。
    """
    source = Path(path)
    resolved = source.resolve(strict=False)
    merged_from_batch = False
    try:
        raw_map = extract_many_with_xmp_priority([resolved], mode=mode)
        merged = dict(raw_map.get(resolved) or {})
        merged_from_batch = True
    except Exception:
        merged = {}
    if not merged:
        merged = extract_pillow_metadata(source)
    merged.setdefault("SourceFile", str(source))
    if not merged_from_batch:
        try:
            from app_common.exif_io.xmp_sidecar import read_xmp_sidecar  # 局部导入避免循环

            xmp_rows = read_xmp_sidecar(str(source))
        except Exception:
            xmp_rows = []
        if xmp_rows:
            merged.update(_xmp_rows_to_flat_dict(source, xmp_rows))
            _overlay_xmp_aliases(merged)
    _overlay_generic_aliases(merged)

    return merged
