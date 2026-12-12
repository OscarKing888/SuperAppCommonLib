# -*- coding: utf-8 -*-
"""Background workers for app_common.file_browser."""
from __future__ import annotations

from app_common.video import VIDEO_EXTENSIONS, is_video, probe_video
from app_common.file_browser._work_pool import METADATA, BrowserPoolClosed
from app_common.file_browser._work_action import MetadataReadAction
from app_common.file_browser._work_policy import WorkKind
from app_common.file_browser._metadata_memory import MetadataMemoryCache, metadata_signatures

import concurrent.futures as _futures
import threading

from app_common.file_browser._browser_core import *
from app_common.perf_probe import elapsed_ms, perf_counter, perf_log, perf_probes_enabled
from app_common.raw_focus_metadata import is_raw_image_path, read_raw_embedded_focus_metadata
from app_common.exif_io.writer import _batch_read_xmp_sidecar
from app_common.exif_io.fast_reader import FAST_READER_EXTENSIONS, fast_read_browser_metadata
from app_common.exif_io import meta_disk_cache, metadata_sqlite
from app_common.exif_io.xmp_sidecar import XmpDirectoryIndex, XmpReadBatch
from app_common.image_formats import HEIF_EXTENSIONS


_RAW_FOCUS_CHECKED_KEY = "_superviewer_raw_focus_checked"
_REPORT_FAST_PATH_CAPTURE_COLUMNS = tuple(_CAPTURE_FIELD_KEYS)
_REPORT_FAST_PATH_BROWSER_COLUMNS = (
    "adj_sharpness",
    "adj_topiq",
    "focus_status",
    "burst_id",
    "burst_position",
    "bird_species_cn",
    "rating",
    "pick",
    "caption",
    "title",
)


def _merge_browser_metadata(previous: dict | None, incoming: dict) -> dict:
    """Partial reads are patches; successful complete reads replace old fields."""
    return {**(previous or {}), **incoming} if incoming.get("_metadata_complete") is False else incoming


def _sparse_browser_metadata(rec: dict, meta: dict) -> dict:
    """Do not turn absent fields in a pending/failed read into explicit clears.

    Match semantic names across EXIF, XMP, report and parsed aliases. Presence,
    rather than truthiness, retains an explicit empty string, list, zero or False.
    """
    names = {str(key).split(":")[-1].removeprefix("report.").lower() for key in rec}
    aliases = {
        "title": {"title", "xptitle", "objectname"},
        "comment": {"comment", "description", "imagedescription", "usercomment", "xpcomment", "caption-abstract", "caption"},
        "tags": {"tags", "photo_tags", "subject", "subjects", "keywords"},
        "color": {"label", "color"},
        "pick": {"pick", "picklabel"},
        "shutter": {"shutter", "shutter_speed", "exposuretime", "shutterspeed"},
        "aperture": {"aperture", "fnumber"},
        "iso": {"iso", "photographicsensitivity", "isospeedratings"},
        "focal_length": {"focal_length", "focallength"},
        "camera_model": {"camera_model", "model", "cameramodelname"},
        "lens_model": {"lens_model", "lensmodel", "lens"},
        "date_time_original": {"date_time_original", "datetimeoriginal", "subsecdatetimeoriginal", "createdate"},
        "city": {"city"},
        "state": {"state", "province-state"},
        "country": {"country", "country-primarylocationname"},
        "sharpness": {"sharpness", "city", "adj_sharpness", "head_sharp"},
        "aesthetic": {"aesthetic", "state", "province-state", "adj_topiq", "state_province"},
        "focus_status": {"focus_status", "country", "country-primarylocationname"},
        "gbif_rarity_100": {"gbif_rarity_100", "event", "birdid_rarity_missing", "birdid_rarity_source"},
        "iucn_category": {"iucn_category", "intellectualgenre", "birdid_rarity_missing", "birdid_rarity_source"},
        "pinyin_name": {"pinyin_name", "bird_species_pinyin", "bird_pinyin", "pinyin"},
    }
    result = {key: value for key, value in meta.items()
              if key == "_metadata_revision" or names.intersection(aliases.get(key, {key.lower()}))}
    result["_metadata_complete"] = False
    # A pending edit says nothing about whether focus extraction ran. Preserve
    # an actual box or explicit RAW check, but do not invent a checked miss.
    result.pop("focus_box_checked", None)
    if meta.get("focus_box") is not None:
        result["focus_box"] = meta["focus_box"]
        result["focus_box_checked"] = True
    elif rec.get(_RAW_FOCUS_CHECKED_KEY):
        result["focus_box_checked"] = True
    if "rating" in names and meta.get("pick") == -1:
        result["pick"] = -1
    if "bird_species_cn" in names:
        result["bird_species_cn"] = _metadata_text_from_candidates(rec, "bird_species_cn")
    # Optional values are omitted by the complete-row parser when empty. A
    # partial row must retain their explicit reset so old values are removed.
    from app_common.bird_sharpness_fields import (
        FIELD_VERDICT, FIELD_HEAD_SIGMA, FIELD_BODY_SIGMA, FIELD_SIGMA, FIELD_REGION, FIELD_BIRD_COUNT,
        FIELD_HEAD_SCORE, FIELD_BODY_SCORE, FIELD_MEAN_SCORE,
    )
    for key in ("burst_id", "burst_position", FIELD_VERDICT, FIELD_HEAD_SIGMA,
                FIELD_BODY_SIGMA, FIELD_SIGMA, FIELD_REGION, FIELD_BIRD_COUNT,
                FIELD_HEAD_SCORE, FIELD_BODY_SCORE, FIELD_MEAN_SCORE):
        if key in names:
            result.setdefault(key, None)
    return result


def _metadata_has_value(value) -> bool:
    return value is not None and (not isinstance(value, str) or value.strip() != "")


def _report_row_has_browser_fast_path(row: dict | None) -> bool:
    """Return True when report.db already has enough browser metadata to skip exiftool."""
    if not isinstance(row, dict) or not row:
        return False
    capture_hits = sum(1 for key in _REPORT_FAST_PATH_CAPTURE_COLUMNS if _metadata_has_value(row.get(key)))
    if capture_hits >= 5:
        return True
    browser_hits = sum(1 for key in _REPORT_FAST_PATH_BROWSER_COLUMNS if _metadata_has_value(row.get(key)))
    return capture_hits >= 3 and browser_hits >= 2


def _flat_metadata_has_browser_fast_path(meta: dict | None) -> bool:
    """Return True when a sidecar/flat metadata dict can satisfy browser columns."""
    if not isinstance(meta, dict) or not meta:
        return False
    capture_hits = sum(
        1
        for key in _REPORT_FAST_PATH_CAPTURE_COLUMNS
        if _metadata_has_value(_metadata_value_from_candidates(meta, key))
    )
    if capture_hits >= 5:
        return True
    browser_hits = sum(
        1
        for key in _REPORT_FAST_PATH_BROWSER_COLUMNS
        if _metadata_has_value(_metadata_value_from_candidates(meta, key))
    )
    return capture_hits >= 3 and browser_hits >= 2

class DirectoryScanWorker(QThread):
    """在后台执行目录扫描与 report.db 加载，完成后通过信号回传结果。"""

    scan_finished = pyqtSignal(str, object, object, object, object)  # (path, files_list, selected_report_cache, full_report_cache_or_none, report_row_by_path)
    scan_progress = pyqtSignal(str, int, int, str)  # (path, found_files, scanned_dirs, current_dir)
    report_scope_progress = pyqtSignal(str, int, int, str)  # (path, processed, total, report_root)
    snapshot_ready = pyqtSignal(str, object)
    context_ready = pyqtSignal(str, object)

    def __init__(
        self,
        path: str,
        recursive: bool,
        report_root: str | None = None,
        report_cache_full: dict | None = None,
        use_report_db: bool = False,
        parent=None,
        include_videos: bool = False,
        snapshot_cache=None,
        use_cached_snapshot: bool = True,
        discover_report_root: bool = False,
    ) -> None:
        super().__init__(parent)
        self._path = path
        self._recursive = recursive
        self._report_root = report_root
        self._report_cache_full = report_cache_full
        self._use_report_db = bool(use_report_db)
        self._include_videos = bool(include_videos)
        self._snapshot_cache = snapshot_cache
        self._use_cached_snapshot = use_cached_snapshot
        self._discover_report_root = discover_report_root
        self.context_loader = None

    def run(self) -> None:
        snapshot_generation = self._snapshot_cache.generation() if self._snapshot_cache is not None else None
        started_at = _time.perf_counter()
        if self._snapshot_cache is not None and self._use_cached_snapshot:
            snapshot = self._snapshot_cache.load(
                self._path, self._recursive, include_videos=self._include_videos,
                use_report_db=self._use_report_db,
            )
            if snapshot is not None and not self.isInterruptionRequested():
                self.snapshot_ready.emit(self._path, snapshot)
        # 先交付已有的目录快照，再在本次扫描线程中读取宿主的目录配置。
        if self.context_loader is not None and not self.isInterruptionRequested():
            try:
                context = self.context_loader(self._path)
            except Exception:
                _log.exception("读取目录配置失败 path=%r", self._path)
                context = None
            if not self.isInterruptionRequested():
                self.context_ready.emit(self._path, context)
        if self.isInterruptionRequested():
            return
        if self._discover_report_root and self._use_report_db:
            root = _report_root_dir_for_file(os.path.join(self._path, "__superviewer_scope_probe__.jpg"), self._path)
            if not root:
                root = find_report_root(self._path, max_levels=0)
            if root != self._report_root:
                self._report_cache_full = None
            self._report_root = root or None
        _log.info(
            "[DirectoryScanWorker.run] START path=%r recursive=%s report_root=%r use_report_db=%s has_cached_full_report=%s",
            self._path,
            self._recursive,
            self._report_root,
            self._use_report_db,
            self._report_cache_full is not None,
        )
        report_cache: dict = {}
        full_report_cache: dict | None = self._report_cache_full if self._use_report_db else None
        report_source_available = self._use_report_db and self._report_cache_full is not None
        try:
            if not self._use_report_db:
                _log.info("[DirectoryScanWorker.run] report load disabled")
            elif self._report_cache_full is not None:
                report_cache = self._report_cache_full
                _log.info("[DirectoryScanWorker.run] reuse cached full report_cache %s entries", len(report_cache))
            else:
                db_dir = self._report_root or self._path
                db = ReportDB.open_if_exists(db_dir)
                if db:
                    report_source_available = True
                    full_report_cache = {}
                    try:
                        for row in db.get_all_photos():
                            if self.isInterruptionRequested():
                                return
                            r = _normalize_report_row_paths(dict(row))
                            stem = r.get("filename")
                            if stem is not None:
                                full_report_cache[stem] = r
                    finally:
                        db.close()
                    report_cache = full_report_cache
                _log.info("[DirectoryScanWorker.run] report_cache loaded %s entries", len(report_cache))
        except Exception as e:
            _log.warning("[DirectoryScanWorker.run] report load failed: %s", e)
        if self.isInterruptionRequested():
            _log.info("[DirectoryScanWorker.run] interrupted after report")
            return
        files: list = []
        report_loaded_at = _time.perf_counter()
        scanned_dirs = 0
        last_progress_at = 0.0
        last_progress_files = 0
        last_progress_dirs = 0
        last_worker_probe_at = 0.0

        def maybe_emit_progress(current_dir: str = "", *, force: bool = False) -> None:
            nonlocal last_progress_at, last_progress_files, last_progress_dirs, last_worker_probe_at
            now = _time.perf_counter()
            if not force and last_progress_at > 0.0 and (now - last_progress_at) < 0.25:
                return
            last_progress_at = now
            last_progress_files = len(files)
            last_progress_dirs = scanned_dirs
            self.scan_progress.emit(
                self._path,
                len(files),
                scanned_dirs,
                os.path.normpath(current_dir) if current_dir else "",
            )
            if perf_probes_enabled() and (force or (now - last_worker_probe_at) >= 2.0):
                last_worker_probe_at = now
                _log.info(
                    "[FILE_BROWSER_PROBE] event=scan_worker_progress path=%r found_files=%s scanned_dirs=%s current_dir=%r",
                    self._path,
                    len(files),
                    scanned_dirs,
                    os.path.normpath(current_dir) if current_dir else "",
                )

        if report_source_available and self._report_root:
            # 当 report.db 有记录时，用 DB 中 current_path（相对选中目录）拼出完整路径，扩展名用 original_path 的（如 .ARW）
            selected_dir = os.path.normpath(self._path)
            report_root = os.path.normpath(self._report_root)
            files, report_cache = _select_report_scope_files(
                selected_dir=selected_dir,
                report_root=report_root,
                full_report_cache=report_cache,
                recursive=self._recursive,
            )
            selected_rel = ""
            if _is_same_or_child_path(report_root, selected_dir):
                try:
                    selected_rel = os.path.relpath(selected_dir, report_root)
                except Exception:
                    selected_rel = ""
            selected_rel_norm = _norm_rel_path_for_match(selected_rel)
            _log.info(
                "[DirectoryScanWorker.run] selected scope files=%s selected_report_cache=%s selected_dir=%r selected_rel=%r report_root=%r",
                len(files), len(report_cache), selected_dir, selected_rel_norm or ".", report_root,
            )
            _log.info(
                "[DirectoryScanWorker.run] 使用 DB current_path 构建文件列表 files=%s，后台校验实际路径",
                len(files),
            )
            try:
                # 旧报告路径的实际文件补充也必须遵守当前目录范围。
                actual_files = _collect_image_files_impl(
                    self._path, self._recursive, cancelled=self.isInterruptionRequested,
                )
                if self.isInterruptionRequested():
                    return
                full_cache = full_report_cache or report_cache or {}
                existing = {_path_key(p) for p in files if p}
                file_index_by_stem = {Path(p).stem: i for i, p in enumerate(files) if p}
                supplemented = 0
                replaced = 0
                for actual_path in actual_files:
                    if self.isInterruptionRequested():
                        return
                    stem = Path(actual_path).stem
                    row = full_cache.get(stem)
                    if not isinstance(row, dict):
                        continue
                    actual_norm = os.path.normpath(actual_path)
                    actual_key = _path_key(actual_norm)
                    if actual_key in existing:
                        continue
                    existing_idx = file_index_by_stem.get(stem)
                    if existing_idx is not None:
                        old_path = files[existing_idx]
                        if old_path and not os.path.isfile(old_path):
                            old_key = _path_key(old_path)
                            files[existing_idx] = actual_norm
                            existing.discard(old_key)
                            existing.add(actual_key)
                            replaced += 1
                        continue
                    files.append(actual_norm)
                    existing.add(actual_key)
                    file_index_by_stem[stem] = len(files) - 1
                    supplemented += 1
                    report_cache[stem] = row
                _log.info(
                    "[DirectoryScanWorker.run] supplement actual files matched_by_stem=%s replaced_missing=%s total_files=%s selected_report_cache=%s",
                    supplemented,
                    replaced,
                    len(files),
                    len(report_cache),
                )
            except Exception as e:
                _log.warning("[DirectoryScanWorker.run] supplement actual files failed: %s", e)
            # Fallback: if DB-based approach produced no files, scan filesystem directly.
            # This handles empty/uninitialized report.db or mismatched paths.
            if not files:
                _log.warning(
                    "[DirectoryScanWorker.run] DB-based scan yielded 0 files, falling back to filesystem scan path=%r",
                    self._path,
                )
                try:
                    for root, dirs, names in os.walk(self._path, topdown=True):
                        if self.isInterruptionRequested():
                            return
                        scanned_dirs += 1
                        dirs[:] = [d for d in dirs if not d.startswith(".")]
                        for name in sorted(names, key=str.lower):
                            if (
                                not is_apple_double_metadata_file(name)
                                and name.lower().endswith(IMAGE_EXTENSIONS)
                            ):
                                files.append(os.path.join(root, name))
                        maybe_emit_progress(root)
                        if not self._recursive:
                            break
                except (PermissionError, OSError) as e:
                    _log.warning("[DirectoryScanWorker.run] fallback scan error: %s", e)
        else:
            try:
                if self._recursive:
                    for root, dirs, names in os.walk(self._path, topdown=True):
                        if self.isInterruptionRequested():
                            _log.info("[DirectoryScanWorker.run] interrupted during walk")
                            return
                        scanned_dirs += 1
                        dirs[:] = [d for d in dirs if not d.startswith(".")]
                        for name in sorted(names, key=str.lower):
                            if (
                                not is_apple_double_metadata_file(name)
                                and name.lower().endswith(IMAGE_EXTENSIONS)
                            ):
                                files.append(os.path.join(root, name))
                        maybe_emit_progress(root)
                else:
                    for entry in sorted(os.scandir(self._path), key=lambda e: e.name.lower()):
                        if self.isInterruptionRequested():
                            return
                        if (
                            entry.is_file()
                            and not is_apple_double_metadata_file(entry.name)
                            and entry.name.lower().endswith(IMAGE_EXTENSIONS)
                        ):
                            files.append(entry.path)
                    scanned_dirs = 1
                    maybe_emit_progress(self._path, force=True)
            except (PermissionError, OSError) as e:
                _log.warning("[DirectoryScanWorker.run] scan error: %s", e)
        scanned_at = _time.perf_counter()
        maybe_emit_progress(self._path, force=True)
        report_row_by_path: dict = {}
        if self._use_report_db:
            last_scope_progress_at = 0.0
            last_scope_progress_counts = None

            def report_scope_progress(processed: int, total: int, report_root: str) -> None:
                nonlocal last_scope_progress_at, last_scope_progress_counts
                now = _time.perf_counter()
                counts = (processed, total)
                if counts == last_scope_progress_counts:
                    return
                if last_scope_progress_counts is not None and processed != total and now - last_scope_progress_at < 0.25:
                    return
                last_scope_progress_at = now
                last_scope_progress_counts = counts
                self.report_scope_progress.emit(self._path, processed, total, report_root)

            try:
                report_scope_progress(0, len(files), self._path)
                scoped_cache, scoped_full_cache, scoped_rows_by_path = _build_report_scope_maps_for_files(
                    files,
                    self._path,
                    should_cancel=self.isInterruptionRequested,
                    progress_callback=report_scope_progress,
                )
                if self.isInterruptionRequested():
                    return
                if scoped_rows_by_path:
                    report_cache = scoped_cache
                    full_report_cache = scoped_full_cache
                    report_row_by_path = scoped_rows_by_path
                    report_source_available = True
                _log.info(
                    "[DirectoryScanWorker.run] report scopes selected=%s full=%s path_rows=%s",
                    len(report_cache or {}),
                    len(full_report_cache or {}),
                    len(report_row_by_path or {}),
                )
            except _ReportScopeBuildCancelled:
                _log.info("[DirectoryScanWorker.run] report scope cancelled path=%r", self._path)
                return
            except Exception as exc:
                _log.warning("[DirectoryScanWorker.run] build report scopes failed: %s", exc)
        if self._include_videos:
            existing = {_path_key(p) for p in files}
            for root, dirs, names in os.walk(self._path):
                if self.isInterruptionRequested():
                    return
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                for name in names:
                    if not is_apple_double_metadata_file(name) and name.lower().endswith(VIDEO_EXTENSIONS):
                        candidate = os.path.join(root, name)
                        if _path_key(candidate) not in existing:
                            files.append(candidate)
                            existing.add(_path_key(candidate))
                maybe_emit_progress(root)
                if not self._recursive:
                    break
        # 分类目录不参与文件名主排序，保留相机文件名的拍摄顺序；同名时才按路径区分。
        # 照片扫描和视频补充共用此顺序，缩略图视图直接沿用扫描结果。
        files.sort(key=lambda p: (Path(p).name.lower(), str(p).lower(), str(p)))
        completed_at = _time.perf_counter()
        _log.info(
            "[DirectoryScanWorker.run] timings path=%r files=%s report_load=%.3fs filesystem=%.3fs report_scope=%.3fs total=%.3fs",
            self._path, len(files), report_loaded_at - started_at,
            scanned_at - report_loaded_at, completed_at - scanned_at, completed_at - started_at,
        )
        _log.info("[DirectoryScanWorker.run] 目录扫描完成：列出 %s 个媒体文件，report_cache %s 条，即将通知主线程加载 EXIF", len(files), len(report_cache))
        _log.info("[DirectoryScanWorker.run] scan done files=%s", len(files))
        if not self.isInterruptionRequested():
            if self._snapshot_cache is not None:
                self._snapshot_cache.remember(
                    self._path, self._recursive,
                    {"files": files, "report_root": self._report_root,
                     "report_cache": report_cache, "report_row_by_path": report_row_by_path,
                     "metadata": {}}, include_videos=self._include_videos,
                    use_report_db=self._use_report_db, persist=True,
                    generation=snapshot_generation,
                )
            self.scan_finished.emit(self._path, files, report_cache, full_report_cache, report_row_by_path)
            _log.info("[DirectoryScanWorker.run] emit scan_finished END")


# ── 后台元数据加载线程 ─────────────────────────────────────────────────────────

def _score_path_lookup_candidate(source_path: str, candidate_path: str, root_dir: str) -> tuple[int, int, int]:
    try:
        source_rel = os.path.relpath(source_path, root_dir)
    except Exception:
        source_rel = source_path
    try:
        cand_rel = os.path.relpath(candidate_path, root_dir)
    except Exception:
        cand_rel = candidate_path
    source_parts = [p.lower() for p in Path(os.path.dirname(source_rel)).parts if p not in ("", ".")]
    cand_parts = [p.lower() for p in Path(os.path.dirname(cand_rel)).parts if p not in ("", ".")]
    common_suffix = 0
    while common_suffix < min(len(source_parts), len(cand_parts)):
        if source_parts[-1 - common_suffix] != cand_parts[-1 - common_suffix]:
            break
        common_suffix += 1
    same_parent = 1 if source_parts and cand_parts and source_parts[-1] == cand_parts[-1] else 0
    return (common_suffix, same_parent, -len(cand_parts))


class PathLookupWorker(QThread):
    resolved = pyqtSignal(str, object)  # (source_path, actual_path_or_none)

    def __init__(self, source_path: str, root_dir: str, parent=None) -> None:
        super().__init__(parent)
        self._source_path = os.path.normpath(source_path) if source_path else ""
        self._root_dir = os.path.normpath(root_dir) if root_dir else ""

    def run(self) -> None:
        source_path = self._source_path
        root_dir = self._root_dir
        actual_path = None
        _log.info("[PathLookupWorker.run] START source=%r root=%r", source_path, root_dir)
        if source_path and os.path.isfile(source_path):
            actual_path = source_path
        elif root_dir and os.path.isdir(root_dir) and source_path:
            target_name = Path(source_path).name.lower()
            best_score = None
            best_path = None
            scanned_dirs = 0
            candidates = 0
            try:
                for walk_root, dirs, names in os.walk(root_dir, topdown=True):
                    if self.isInterruptionRequested():
                        _log.info("[PathLookupWorker.run] interrupted source=%r", source_path)
                        return
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    scanned_dirs += 1
                    for name in names:
                        if name.lower() != target_name:
                            continue
                        candidate = os.path.normpath(os.path.join(walk_root, name))
                        score = _score_path_lookup_candidate(source_path, candidate, root_dir)
                        candidates += 1
                        if best_score is None or score > best_score:
                            best_score = score
                            best_path = candidate
                actual_path = best_path
                _log.info(
                    "[PathLookupWorker.run] END source=%r root=%r scanned_dirs=%s candidates=%s actual=%r",
                    source_path,
                    root_dir,
                    scanned_dirs,
                    candidates,
                    actual_path,
                )
            except Exception as e:
                _log.warning("[PathLookupWorker.run] failed source=%r root=%r: %s", source_path, root_dir, e)
        self.resolved.emit(source_path, actual_path)


def _metadata_chunk_size_for_worker_count(total: int, worker_count: int) -> int:
    total_count = max(1, int(total or 0))
    requested_workers = max(1, int(worker_count or 1))
    max_chunk_size = max(1, _METADATA_CHUNK_SIZE)
    if requested_workers >= 8:
        max_chunk_size = max(1, min(max_chunk_size, 75))
    if total_count <= requested_workers:
        return 1
    target_chunk_size = (total_count + requested_workers - 1) // requested_workers
    return max(1, min(max_chunk_size, target_chunk_size))


class MetadataLoader(QThread):
    """
    批量读取图像文件的列表列元数据。
    通过 PhotoMetaDataProxy 做分块查询；每个 chunk 完成后立即把结果回推到主线程。
    """

    metadata_batch_ready = pyqtSignal(object)  # dict {norm_path: metadata_dict}
    focus_cache_batch_ready = pyqtSignal(object)  # dict {source_path: {"focus_box": tuple, "used_path": str}}
    progress_updated = pyqtSignal(int, int)  # (current_count, total_count)

    def __init__(
        self,
        paths: list,
        meta_proxy: PhotoMetaDataProxy,
        focus_source_paths: dict[str, str | tuple[str, ...]] | None = None,
        metadata_tags: list[str] | None = None,
        report_rows_by_path: dict[str, dict] | None = None,
        worker_count: int | None = None,
        selected_dir: str | None = None,
        parent=None,
        work_pool=None,
        memory_cache: MetadataMemoryCache | None = None,
    ) -> None:
        super().__init__(parent)
        self._work_pool = work_pool
        self._memory_cache = memory_cache
        self._sqlite_cache = metadata_sqlite.get_cache() if memory_cache is not None else None
        self._sidecar_index = XmpDirectoryIndex()
        self._paths = list(paths)
        self._meta_proxy = meta_proxy
        self._selected_dir = str(selected_dir or "") or None
        self._focus_source_paths = {
            os.path.normpath(display_path): tuple(os.path.normpath(path) for path in
                ((source_path,) if isinstance(source_path, str) else source_path) if path)
            for display_path, source_path in (focus_source_paths or {}).items()
            if display_path and source_path
        }
        self._metadata_tags = list(metadata_tags or [])
        self._report_rows_by_path = {
            os.path.normpath(path): dict(row)
            for path, row in (report_rows_by_path or {}).items()
            if path and isinstance(row, dict)
        }
        try:
            self._worker_count = max(1, int(worker_count or 1))
        except Exception:
            self._worker_count = 1
        self._stop_flag = False
        self._emitted_records = {}

    def stop(self) -> None:
        self._stop_flag = True
        self.requestInterruption()
        if self._work_pool is not None:
            self._work_pool.cancel_pending()

    def _stopped(self) -> bool:
        return self._stop_flag or self.isInterruptionRequested()

    def _run_shared(self):
        # 单个慢文件最多拖住这一小批，其他线程持续提交增量结果。
        chunk_size = min(8, _metadata_chunk_size_for_worker_count(len(self._paths), self._work_pool.max_workers))
        chunks = iter(self._paths[i:i + chunk_size] for i in range(0, len(self._paths), chunk_size))
        pending = {}
        processed = 0
        exhausted = False
        started = perf_counter()
        producer = None
        try:
            producer = self._work_pool.begin_producer(WorkKind.METADATA)
            while not self._stopped() and (pending or not exhausted):
                while not exhausted and not self._stopped() and len(pending) < self._work_pool.max_workers:
                    chunk = next(chunks, None)
                    if chunk is None:
                        exhausted = True
                        break
                    future = self._work_pool.submit_action(
                        MetadataReadAction(self._read_parse_chunk, chunk, cancelled=self._stopped),
                        kind=WorkKind.METADATA, priority=METADATA)
                    pending[future] = len(chunk)
                # 队列撤销也会通知 Future，单批结束即可补投，无需轮询全部线程。
                done, _ = _futures.wait(pending, return_when=_futures.FIRST_COMPLETED)
                for future in done:
                    count = pending.pop(future)
                    if future.cancelled() or self._stopped():
                        continue
                    try:
                        batch, focus, count = future.result()
                    except Exception:
                        _log.exception('[metadata.pool] chunk failed')
                        batch, focus = {}, {}
                    self._emit_metadata_chunk(batch, focus)
                    processed += count
                    self.progress_updated.emit(processed, len(self._paths))
        except BrowserPoolClosed:
            self._stop_flag = True
        finally:
            for future in pending:
                self._work_pool.cancel(future)
            # QThread 的 finished 必须晚于本任务所有 pool 回调结束。
            _futures.wait(pending)
            self._work_pool.end_producer(WorkKind.METADATA, producer)
            _log.info('[metadata.pool] finished processed=%s/%s elapsed_ms=%.1f pool=%s',
                      processed, len(self._paths), elapsed_ms(started), self._work_pool.snapshot())

    def run(self) -> None:
        self._emit_cached_snapshot()
        if self._work_pool is not None:
            self._run_shared()
            return
        if not self._paths or self._stop_flag:
            _log.debug("[MetadataLoader.run] no paths or stopped")
            return
        run_t0 = perf_counter()
        processed = 0
        chunk_count = 0
        chunk_size = 0
        active_worker_count = 0
        completed = False
        _log.info("[MetadataLoader.run] START paths=%s worker_count=%s", len(self._paths), self._worker_count)
        try:
            paths = self._paths
            total = len(paths)
            chunk_size = _metadata_chunk_size_for_worker_count(total, self._worker_count)
            chunks = [paths[i : i + chunk_size] for i in range(0, total, chunk_size)]
            chunk_count = len(chunks)
            worker_count = max(1, min(self._worker_count, len(chunks)))
            active_worker_count = worker_count
            perf_log(
                _log,
                "[metadata.run] start paths=%s chunks=%s chunk_size=%s requested_workers=%s active_workers=%s tags=%s report_rows=%s",
                total,
                chunk_count,
                chunk_size,
                self._worker_count,
                active_worker_count,
                len(self._metadata_tags),
                len(self._report_rows_by_path),
            )
            if worker_count <= 1 or len(chunks) <= 1:
                for chunk in chunks:
                    if self._stopped():
                        _log.info("[MetadataLoader.run] interrupted")
                        return
                    parsed_batch, focus_batch, processed_count = self._read_parse_chunk(chunk)
                    if self._stopped():
                        return
                    self._emit_metadata_chunk(parsed_batch, focus_batch)
                    processed += processed_count
                    self.progress_updated.emit(min(processed, total), total)
                completed = True
                return

            with _futures.ThreadPoolExecutor(
                max_workers=worker_count,
                thread_name_prefix="file-metadata",
            ) as executor:
                future_to_len = {
                    executor.submit(self._read_parse_chunk, chunk): len(chunk)
                    for chunk in chunks
                }
                for future in _futures.as_completed(future_to_len):
                    chunk_len = future_to_len[future]
                    if self._stopped():
                        for pending in future_to_len:
                            pending.cancel()
                        _log.info("[MetadataLoader.run] interrupted")
                        return
                    processed_count = chunk_len
                    try:
                        parsed_batch, focus_batch, parsed_count = future.result()
                        processed_count = parsed_count
                    except Exception as exc:
                        _log.warning("[MetadataLoader.run] chunk failed: %s", exc)
                        parsed_batch = {}
                        focus_batch = {}
                    if self._stopped():
                        return
                    self._emit_metadata_chunk(parsed_batch, focus_batch)
                    processed += processed_count
                    self.progress_updated.emit(min(processed, total), total)
            completed = True
        except Exception as e:
            _log.warning("[MetadataLoader.run] exception: %s", e)
        finally:
            perf_log(
                _log,
                "[metadata.run] end status=%s processed=%s/%s chunks=%s chunk_size=%s active_workers=%s elapsed_ms=%.1f",
                "completed" if completed else ("stopped" if self._stopped() else "failed"),
                min(processed, len(self._paths)),
                len(self._paths),
                chunk_count,
                chunk_size,
                active_worker_count,
                elapsed_ms(run_t0),
            )
            _log.info("[MetadataLoader.run] END")

    def _emit_cached_snapshot(self):
        """Deliver saved metadata before any stat, scan, XML or EXIF work."""
        if self._memory_cache is None or self._stopped():
            return
        from app_common.exif_io.metadata_store import get_store
        store = get_store()
        started = perf_counter()
        emitted = 0
        for start in range(0, len(self._paths), 256):
            if self._stopped():
                return
            paths = self._paths[start:start + 256]
            # SQLite snapshots include committed edits even before XMP sync.
            try:
                saved = store.read_many(paths, profile="browser")
            except Exception as exc:
                _log.warning("[metadata.snapshot] SQLite read failed: %s", exc)
                saved = {}
            if self._stopped():
                return
            # 完整快照应替换会话中的旧值，避免已移除的标题等字段在首屏短暂重现。
            # 只有缺失项和待同步的局部补丁需要复制旧记录。
            fallback = [path for path in paths
                        if (row := saved.get(os.path.normpath(path))) is None
                        or row.get("_metadata_complete") is False]
            cached = self._memory_cache.peek_many(fallback) if fallback else {}
            for path, record in saved.items():
                cached[path] = _merge_browser_metadata(cached.get(path), record)
            parsed = {}
            for path, record in cached.items():
                meta = self._parse_rec(record)
                species = str(record.get("XMP-superpicky:bird_species_cn") or record.get("bird_species_cn") or "").strip()
                if species:
                    meta["bird_species_cn"] = species
                parsed[path] = meta
            self._emit_metadata_chunk(parsed, {})
            emitted += len(parsed)
        _log.info("[metadata.snapshot] files=%s cached=%s elapsed_ms=%.1f",
                  len(self._paths), emitted, elapsed_ms(started))

    def _read_parse_chunk(self, chunk: list[str]) -> tuple[dict, dict, int]:
        if self._stopped():
            return {}, {}, 0
        chunk_t0 = perf_counter()
        batch = self._read_metadata_batch(chunk)
        if self._stopped():
            return {}, {}, 0
        read_ms = elapsed_ms(chunk_t0)
        focus_t0 = perf_counter()
        focus_batch = self._build_focus_cache_batch(chunk) if self._should_prefetch_focus_cache() else {}
        focus_ms = elapsed_ms(focus_t0)
        parse_t0 = perf_counter()
        parsed_batch: dict = {}
        focus_box_count = 0
        checked_focus_count = 0
        for norm_path, flat in batch.items():
            if self._stopped():
                return parsed_batch, focus_batch, len(chunk)
            meta = self._parse_rec(flat)
            if meta.get("focus_box") is not None:
                focus_box_count += 1
            if meta.get("focus_box_checked"):
                checked_focus_count += 1
            species_cn = str(flat.get("XMP-superpicky:bird_species_cn") or flat.get("bird_species_cn") or "").strip()
            if species_cn:
                meta["bird_species_cn"] = species_cn
            parsed_batch[norm_path] = meta
            _log.debug(
                "[MetadataLoader.run] path=%r title=%r rating=%s pick=%s",
                norm_path, meta.get("title", ""), meta.get("rating"), meta.get("pick"),
            )
        parse_ms = elapsed_ms(parse_t0)
        perf_log(
            _log,
            "[metadata.chunk] thread=%s paths=%s parsed=%s focus_checked=%s focus_box=%s read_ms=%.1f focus_cache_ms=%.1f parse_ms=%.1f total_ms=%.1f",
            threading.current_thread().name,
            len(chunk),
            len(parsed_batch),
            checked_focus_count,
            focus_box_count,
            read_ms,
            focus_ms,
            parse_ms,
            elapsed_ms(chunk_t0),
        )
        return parsed_batch, focus_batch, len(chunk)

    def _emit_metadata_chunk(self, parsed_batch: dict, focus_batch: dict) -> None:
        if focus_batch and not self._stopped():
            _log.debug("[MetadataLoader.run] emit focus_cache_batch_ready batch=%s", len(focus_batch))
            self.focus_cache_batch_ready.emit(focus_batch)
        if self._memory_cache is not None:
            parsed_batch = {path: record for path, record in parsed_batch.items()
                            if self._emitted_records.get(path) != record}
            self._emitted_records.update(parsed_batch)
        if parsed_batch and not self._stopped():
            _log.debug("[MetadataLoader.run] emit metadata_batch_ready batch=%s", len(parsed_batch))
            self.metadata_batch_ready.emit(parsed_batch)

    def _should_prefetch_focus_cache(self) -> bool:
        """
        文件列表 metadata 加载阶段不要再同步触发第二次 metadata 扫描。

        焦点框预热应走独立 worker；这里若继续顺手批量读一遍 RAW metadata，
        会直接拖慢列表 metadata 完成时间，导致用户感觉“排序一直不可用”。
        """
        return False

    def _read_metadata_batch(self, paths: list[str]) -> dict[str, dict]:
        cache = self._memory_cache
        if cache is None:
            return self._read_metadata_batch_uncached(paths)
        from app_common.exif_io.metadata_store import get_store
        store = get_store()
        started = perf_counter()
        sample = XmpReadBatch()
        signatures = metadata_signatures(paths, self._metadata_tags, self._report_rows_by_path,
                                         directory_index=self._sidecar_index, sample=sample)
        if self._stopped():
            return {}
        disk = self._sqlite_cache
        revision = disk.revision()
        memory_hits, missing, generations = [], [], {}
        for path in paths:
            norm = os.path.normpath(path)
            found, generations[norm] = cache.touch(path, signatures.get(norm), drop_stale=True)
            (memory_hits if found else missing).append(norm)
        hits = len(memory_hits)
        disk_hits = disk.get_many(metadata_sqlite.BROWSER_NAMESPACE,
                                  {p: signatures.get(p) for p in missing}) if missing else {}
        if self._stopped():
            return {}
        for norm, record in disk_hits.items():
            cache.store(norm, signatures[norm], record, generations[norm])
        try:
            # 内存或重启后的兼容缓存整批命中时，直接核对持久快照和待同步编辑。
            # 原始记录只更新 LRU，不再深复制、重读同一侧车或重复导入 SQL。
            if paths and len(signatures) == len(paths) == hits + len(disk_hits):
                saved = store.read_many(signatures, profile="browser", signatures=signatures)
                if saved.keys() == signatures.keys():
                    self._log_cache_stats(len(paths), hits, len(disk_hits), 0, started)
                    return saved
            expected_revisions = store.revisions(paths, signatures=signatures)
        except Exception as exc:
            _log.warning("[metadata.snapshot] SQLite revision read failed: %s", exc)
            store, expected_revisions = None, None
        result = dict(disk_hits)
        missing = [p for p in missing if p not in disk_hits]
        for norm in memory_hits:
            record, generations[norm] = cache.lookup(norm, signatures[norm])
            if record is None:
                missing.append(norm)  # 同时有其他 worker 淘汰了该条目。
            else:
                result[norm] = record
        failed = set()
        fresh = {}
        if missing and not self._stopped():
            fresh = self._read_metadata_batch_uncached(missing, failed_paths=failed, sample=sample)
            result.update(fresh)
        if self._stopped():
            return {}
        # 混合命中的批次只复核一次，避免分别为命中和未命中的同 stem 照片重读侧车。
        after = metadata_signatures(result, self._metadata_tags, self._report_rows_by_path,
                                    directory_index=self._sidecar_index)
        pending, persistable = {}, {}
        for norm, record in result.items():
            if self._stopped():
                return {}
            signature = signatures.get(norm)
            if (norm in failed or signature is None or after.get(norm) != signature
                    or not cache.generation_is_current(generations[norm])):
                continue
            if norm in fresh:
                cache.store(norm, signature, record, generations[norm])
                if not cache.generation_is_current(generations[norm]):
                    continue
                sidecar = signature[1]
                pending[norm] = (signature, record, sidecar[0] if sidecar else None)
            persistable[norm] = record
        if pending and not self._stopped():
            disk.put_many(metadata_sqlite.BROWSER_NAMESPACE, pending, revision)
        if store is not None and not self._stopped() and result:
            try:
                if persistable:
                    store.remember_many(persistable, profile="browser", signatures=signatures,
                                        expected_revisions=expected_revisions).result()
                # A newer SQL commit wins even when its XMP synchronization finished
                # while this source read was in flight.
                result.update(store.read_many(paths, profile="browser"))
            except Exception as exc:
                _log.warning("[metadata.snapshot] SQLite cache update failed: %s", exc)
        # 旧快照可暂时展示并保留已提交编辑，但不能把失败或读中变化误报成一次成功的完整读取。
        for norm in result.keys() - persistable.keys():
            result[norm] = dict(result[norm], _metadata_complete=False)
        self._log_cache_stats(len(paths), hits, len(disk_hits), len(missing), started)
        return result

    def _log_cache_stats(self, total, hits, sqlite_hits, misses, started):
        stats = self._memory_cache.stats()
        _log.info("[metadata.memory] paths=%s hits=%s sqlite_hits=%s misses=%s entries=%s bytes=%s elapsed_ms=%.1f",
                  total, hits, sqlite_hits, misses, stats["entries"], stats["bytes"], elapsed_ms(started))

    def _read_metadata_batch_uncached(self, paths: list[str], *, failed_paths=None,
                                      sample: XmpReadBatch | None = None) -> dict[str, dict]:
        failed_paths = set() if failed_paths is None else failed_paths
        batch_t0 = perf_counter()
        norm_paths = [os.path.normpath(p) for p in paths]
        original_by_norm = {os.path.normpath(p): p for p in paths}
        result: dict[str, dict] = {norm: {"SourceFile": norm} for norm in norm_paths}
        raw_batch: dict[str, dict] = {}

        sidecar_batch: dict[str, dict] = {}
        sidecar_t0 = perf_counter()
        try:
            sidecar_batch = _batch_read_xmp_sidecar(paths, directory_index=self._sidecar_index, sample=sample)
        except Exception as exc:
            _log.warning("[MetadataLoader._read_metadata_batch] XMP sidecar read failed: %s", exc)
            failed_paths.update(norm_paths)
            sidecar_batch = {}
        # 底层对损坏/暂时不可读的 XML 返回空记录；保守地不缓存这种降级结果。
        # 合法但无任何字段的空侧车也会重试，不把一次读取故障当成永久空值。
        if sample is not None:
            failed_paths.update(norm for norm in norm_paths
                                if norm in sample.sidecars and len(sidecar_batch.get(norm, {})) <= 1)
        sidecar_ms = elapsed_ms(sidecar_t0)
        if self._stopped():
            return {}

        report_fast_paths: list[str] = []
        xmp_fast_paths: list[str] = []
        exiftool_paths: list[str] = []
        for norm_path in norm_paths:
            report_row = self._report_rows_by_path.get(norm_path)
            original_path = original_by_norm.get(norm_path, norm_path)
            # HIF 的相机焦点/方向不在报告或侧车的拍摄字段中；跳过源文件会
            # 把“尚未读取”误报成“无焦点”，晚到的列表缓存还会清掉预览焦点。
            if os.path.splitext(norm_path)[1].lower() in HEIF_EXTENSIONS:
                exiftool_paths.append(original_path)
            elif _report_row_has_browser_fast_path(report_row):
                report_fast_paths.append(original_path)
            elif _flat_metadata_has_browser_fast_path(sidecar_batch.get(norm_path)):
                xmp_fast_paths.append(original_path)
            else:
                exiftool_paths.append(original_path)

        # 普通 exiftool 批量路径已经包含焦点相关标签；只在 report 快速路径跳过
        # exiftool 时补读 RAW 内嵌焦点，避免每张 RAW 被 exifread 重复扫描。
        raw_focus_t0 = perf_counter()
        raw_focus_batch = self._read_raw_embedded_focus_batch(report_fast_paths) if report_fast_paths else {}
        if self._stopped():
            return {}
        raw_focus_ms = elapsed_ms(raw_focus_t0)
        for norm_path, focus_meta in raw_focus_batch.items():
            if norm_path in result and focus_meta:
                result[norm_path].update(focus_meta)

        # Tier1 磁盘缓存：按 (mtime, size) 命中上次的「文件派生」结果，跳过文件读取。
        # 只缓存文件本身的拍摄/对焦字段，sidecar/report 仍在每次加载时新读合并，故无需额外失效。
        disk_cache_t0 = perf_counter()
        cache_stats: dict[str, tuple[float, int]] = {}
        cache_db_by_norm: dict[str, str] = {}
        db_by_directory = {}
        for path in exiftool_paths:
            if self._stopped():
                return {}
            # 此库只写入快速读取器生成的记录，HIF、视频等不可能命中。
            if os.path.splitext(path)[1].lower() not in FAST_READER_EXTENSIONS:
                continue
            norm = os.path.normpath(path)
            try:
                st = os.stat(path)
            except OSError:
                continue
            cache_stats[norm] = (st.st_mtime, st.st_size)
            try:
                directory = os.path.dirname(norm)
                if directory not in db_by_directory:
                    db_by_directory[directory] = _meta_disk_cache_db_path_for_file(path, self._selected_dir)
                cache_db_by_norm[norm] = db_by_directory[directory]
            except Exception:
                pass
        cache_hits: dict[str, dict] = {}
        if cache_stats:
            by_db: dict[str, dict[str, tuple[float, int]]] = {}
            for norm, st in cache_stats.items():
                db = cache_db_by_norm.get(norm)
                if db:
                    by_db.setdefault(db, {})[norm] = st
            for db, group in by_db.items():
                try:
                    cache_hits.update(meta_disk_cache.get_many(db, group))
                except Exception as exc:
                    _log.debug("[MetadataLoader._read_metadata_batch] disk cache get failed: %s", exc)
        for norm_path, flat in cache_hits.items():
            if norm_path in result and flat:
                result[norm_path].update(flat)
        disk_cache_ms = elapsed_ms(disk_cache_t0)

        to_read_paths = [p for p in exiftool_paths if os.path.normpath(p) not in cache_hits]

        # Tier2 进程内快速读取：相机直出 RAW/JPEG/TIFF 的拍摄/对焦字段由 exifread 取得，
        # 避免每张文件启动 exiftool 子进程。用户可写元数据已由上方 sidecar 合并覆盖。
        fast_t0 = perf_counter()
        fast_records: dict = {}
        fallback_paths = to_read_paths
        if to_read_paths:
            try:
                fast_records, fallback_paths = fast_read_browser_metadata(to_read_paths)
                for norm_path, flat in fast_records.items():
                    if norm_path in result and flat:
                        result[norm_path].update(flat)
            except Exception as exc:
                _log.warning("[MetadataLoader._read_metadata_batch] fast_read failed: %s", exc)
                fast_records = {}
                fallback_paths = to_read_paths
        fast_ms = elapsed_ms(fast_t0)
        if self._stopped():
            return {}

        # 把本批新读到的「文件派生」快速结果写回磁盘缓存（仅 fast 结果，绝不含 sidecar/report）。
        if fast_records and cache_stats:
            store_by_db: dict[str, dict[str, tuple[float, int, dict]]] = {}
            for norm_path, flat in fast_records.items():
                st = cache_stats.get(norm_path)
                db = cache_db_by_norm.get(norm_path)
                if not st or not db or not flat:
                    continue
                store_by_db.setdefault(db, {})[norm_path] = (st[0], st[1], flat)
            for db, items in store_by_db.items():
                try:
                    meta_disk_cache.put_many(db, items)
                except Exception as exc:
                    _log.debug("[MetadataLoader._read_metadata_batch] disk cache put failed: %s", exc)

        # Tier3 兜底：快速路径未覆盖（HEIF/PNG/读取失败/字段不齐）的文件才走 exiftool。
        read_batch_t0 = perf_counter()
        if fallback_paths:
            try:
                raw_batch = read_batch_metadata(
                    fallback_paths,
                    tags=self._metadata_tags or None,
                    # 侧车已按目录索引读过。只取原图，避免重复扫描，也防止把侧车当成原图读取成功。
                    use_cache=False, include_sidecars=False,
                )
                failed_paths.update(os.path.normpath(p) for p in fallback_paths
                                    if len(raw_batch.get(os.path.normpath(p), {})) <= 1
                                    or raw_batch.get(os.path.normpath(p), {}).get("Error"))
                for norm_path, flat in raw_batch.items():
                    if norm_path in result and flat:
                        result[norm_path].update(flat)
            except Exception as exc:
                _log.warning("[MetadataLoader._read_metadata_batch] read_batch_metadata failed: %s", exc)
                failed_paths.update(os.path.normpath(p) for p in fallback_paths)
        read_batch_ms = elapsed_ms(read_batch_t0)
        merge_t0 = perf_counter()
        raw_focus_merge_count = len(raw_focus_batch)
        report_merge_count = 0
        report_xmp_restore_count = 0
        report_raw_key_restore_count = 0
        for norm_path in norm_paths:
            report_row = self._report_rows_by_path.get(norm_path)
            if not isinstance(report_row, dict):
                continue
            report_merge_count += 1
            fallback = report_row
            if norm_path in raw_batch or norm_path in fast_records or norm_path in cache_hits:
                # 报告转换会同时生成 EXIF、裸键和 XMP-superpicky 别名。仅对缺失列转换，
                # 否则即使保留了原图的 ExifIFD:ISO，列表也会优先取到报告投影的旧 iso。
                source = result[norm_path]
                supplied = {}
                for column, keys in _CAPTURE_FIELD_KEYS.items():
                    if _metadata_has_value(report_row.get(column)):
                        value = _metadata_value_from_candidates(source, *keys)
                        if _metadata_has_value(value):
                            supplied[column] = value
                if supplied:
                    source.update(supplied)
                    fallback = {key: value for key, value in report_row.items() if key not in supplied}
            try:
                flat = report_row_to_exiftool_style(fallback, norm_path)
            except Exception:
                flat = {"SourceFile": norm_path}
            for key, value in flat.items():
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                key_text = str(key or "").strip()
                if not key_text:
                    continue
                if key_text.startswith("XMP"):
                    result[norm_path].setdefault(key_text, value)
                    report_xmp_restore_count += 1
                else:
                    result[norm_path].setdefault(key_text, value)
                    report_raw_key_restore_count += 1
            for key, value in report_row.items():
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                key_text = str(key or "").strip()
                if not key_text:
                    continue
                result[norm_path].setdefault(f"report.{key_text}", value)
                if f"XMP-superpicky:{key_text}" not in result[norm_path]:
                    result[norm_path].setdefault(key_text, value)
            focus_flat = raw_focus_batch.get(norm_path, {})
            if isinstance(focus_flat, dict) and focus_flat:
                result[norm_path].update(focus_flat)
        # 同一份侧车只合并一次。即使原图带内嵌 XMP、报告也有同名字段，仍以侧车为准。
        for norm_path, sidecar in sidecar_batch.items():
            if norm_path in result and sidecar:
                result[norm_path].update(sidecar)
                if sidecar.get("XMP-superpicky:metadata_cleared_fields"):
                    from app_common.exif_io.metadata_store import apply_fields
                    clears = {key: "" for key, value in sidecar.items()
                              if key.startswith("XMP-") and value == ""}
                    result[norm_path] = apply_fields(result[norm_path], clears)
        merge_ms = elapsed_ms(merge_t0)
        perf_log(
            _log,
            "[metadata.read_batch] thread=%s paths=%s raw_focus_paths=%s report_fast_paths=%s xmp_fast_paths=%s exiftool_paths=%s disk_cache_hits=%s fast_hits=%s exiftool_fallback=%s raw_batch_entries=%s report_rows=%s raw_focus_ms=%.1f sidecar_ms=%.1f disk_cache_ms=%.1f fast_ms=%.1f read_batch_ms=%.1f merge_ms=%.1f total_ms=%.1f tags=%s xmp_restore=%s raw_restore=%s",
            threading.current_thread().name,
            len(norm_paths),
            raw_focus_merge_count,
            len(report_fast_paths),
            len(xmp_fast_paths),
            len(exiftool_paths),
            len(cache_hits),
            len(fast_records),
            len(fallback_paths),
            len(raw_batch) if isinstance(raw_batch, dict) else 0,
            report_merge_count,
            raw_focus_ms,
            sidecar_ms,
            disk_cache_ms,
            fast_ms,
            read_batch_ms,
            merge_ms,
            elapsed_ms(batch_t0),
            len(self._metadata_tags),
            report_xmp_restore_count,
            report_raw_key_restore_count,
        )
        # 视频探测结果同样持久化，重新打开目录不再逐文件启动 ffprobe。
        for path in paths:
            if self._stopped():
                break
            if is_video(path):
                norm = os.path.normpath(path)
                try:
                    result[norm]["video_info"] = probe_video(path, cancelled=self._stopped)
                except Exception as exc:
                    _log.warning("Video metadata failed path=%r: %s", path, exc)
                    result[norm]["video_info"] = {}
                    failed_paths.add(norm)
        for norm in failed_paths:
            if norm in result:
                result[norm]["_metadata_complete"] = False
        return result

    def _read_raw_embedded_focus_batch(self, paths: list[str]) -> dict[str, dict]:
        probe_enabled = perf_probes_enabled()
        batch_t0 = perf_counter()
        result: dict[str, dict] = {}
        raw_candidates = 0
        metadata_hits = 0
        slowest_path = ""
        slowest_ms = 0.0
        for path in paths:
            if self._stopped():
                break
            if not is_raw_image_path(path):
                continue
            raw_candidates += 1
            norm_path = os.path.normpath(path)
            result[norm_path] = {"SourceFile": norm_path, _RAW_FOCUS_CHECKED_KEY: True}
            file_t0 = perf_counter()
            focus_meta = read_raw_embedded_focus_metadata(path)
            file_ms = elapsed_ms(file_t0)
            if file_ms > slowest_ms:
                slowest_ms = file_ms
                slowest_path = norm_path
            if focus_meta:
                metadata_hits += 1
                result[norm_path].update(focus_meta)
        if probe_enabled and raw_candidates:
            perf_log(
                _log,
                "[metadata.raw_focus] thread=%s raw_candidates=%s hits=%s checked=%s slowest_ms=%.1f slowest=%r total_ms=%.1f",
                threading.current_thread().name,
                raw_candidates,
                metadata_hits,
                len(result),
                slowest_ms,
                slowest_path,
                elapsed_ms(batch_t0),
            )
        return result

    @staticmethod
    def _parse_focus_float(raw) -> float | None:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            return float(text)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _clamp_focus_value(value: float) -> float:
        return max(0.0, min(1.0, float(value)))

    @classmethod
    def _focus_box_from_center(
        cls,
        center_x: float,
        center_y: float,
        span_x: float,
        span_y: float,
    ) -> tuple[float, float, float, float]:
        cx = cls._clamp_focus_value(center_x)
        cy = cls._clamp_focus_value(center_y)
        sx = max(0.001, min(1.0, float(span_x)))
        sy = max(0.001, min(1.0, float(span_y)))
        return (
            cls._clamp_focus_value(cx - sx / 2.0),
            cls._clamp_focus_value(cy - sy / 2.0),
            cls._clamp_focus_value(cx + sx / 2.0),
            cls._clamp_focus_value(cy + sy / 2.0),
        )

    @classmethod
    def _build_report_focus_box(cls, rec: dict) -> tuple[float, float, float, float] | None:
        focus_x = cls._parse_focus_float(_metadata_value_from_candidates(rec, "focus_x"))
        focus_y = cls._parse_focus_float(_metadata_value_from_candidates(rec, "focus_y"))
        if focus_x is None or focus_y is None:
            return None
        if focus_x <= 1.0 and focus_y <= 1.0:
            return cls._focus_box_from_center(focus_x, focus_y, 0.045, 0.045)
        width = cls._parse_focus_float(
            _metadata_value_from_candidates(
                rec,
                "ExifImageWidth",
                "EXIF:ExifImageWidth",
                "ImageWidth",
                "File:ImageWidth",
                "RawImageWidth",
            )
        )
        height = cls._parse_focus_float(
            _metadata_value_from_candidates(
                rec,
                "ExifImageHeight",
                "EXIF:ExifImageHeight",
                "ImageHeight",
                "File:ImageHeight",
                "RawImageHeight",
            )
        )
        if not width or not height or width <= 0 or height <= 0:
            return None
        return cls._focus_box_from_center(
            focus_x / width,
            focus_y / height,
            min(0.12, max(0.02, 128.0 / width)),
            min(0.12, max(0.02, 128.0 / height)),
        )

    @classmethod
    def _build_focus_box_from_metadata(cls, rec: dict) -> tuple[float, float, float, float] | None:
        if not isinstance(rec, dict) or not rec:
            return None
        try:
            camera_type = resolve_focus_camera_type_from_metadata(rec)
            focus_box = extract_focus_box_for_display(rec, 1, 1, camera_type=camera_type)
        except Exception:
            focus_box = None
        if focus_box:
            return focus_box
        if rec.get(_RAW_FOCUS_CHECKED_KEY):
            return None
        return cls._build_report_focus_box(rec)

    @classmethod
    def _parse_rec(cls, rec: dict) -> dict:
        # 注释、标签、星级等均来自已合并的侧车、文件和报告字段，保留各提供方的兼容键名。
        comment = _metadata_comment_from_meta(rec)
        tags = _metadata_tags_from_meta(rec)
        # 标题仍保留在 meta 里，供旧代码和缩略图兼容使用。
        title = (
            rec.get("XMP-dc:Title") or rec.get("XMP-dc:title")
            or rec.get("IFD0:XPTitle") or rec.get("IPTC:ObjectName") or ""
        )
        color = rec.get("XMP-xmp:Label") or ""
        rating_raw = _first_non_empty(
            rec.get("XMP-xmp:Rating"),
            rec.get("XMP:Rating"),
            rec.get("XMP-xmp:rating"),
            rec.get("rating"),
        )
        try:
            rating_num = int(float(str(rating_raw or 0)))
        except Exception:
            rating_num = 0
        rating = max(0, min(5, rating_num))
        # Pick/Reject 旗标（1=精选🏆, 0=无旗标, -1=排除🚫）
        # 实际 XMP 多为 <xmpDM:pick>1</xmpDM:pick>（Dynamic Media 命名空间），其次 xmp:Pick 等
        pick_raw = (
            rec.get("XMP-xmpDM:pick") or rec.get("XMP-xmpDM:Pick")
            or rec.get("XMP-xmp:Pick") or rec.get("XMP-xmp:PickLabel")
            or rec.get("XMP-1.0:Pick") or rec.get("XMP-1.0:PickLabel")
            or rec.get("XMP-lr:Pick") or rec.get("XMP-lr:PickLabel")
            or rec.get("XMP:Pick") or rec.get("XMP:PickLabel")
            or rec.get("pick")
            or ""
        )
        try:
            s = str(pick_raw).strip().lower()
            if s in ("true", "1", "yes"):
                pick = 1
            elif s in ("false", "0", "no", ""):
                pick = 0
            elif s in ("-1", "reject"):
                pick = -1
            else:
                pick = max(-1, min(1, int(float(s))))
        except Exception:
            pick = 0
        if pick == 0 and rating_num < 0:
            pick = -1

        # 城市 = 锐度（XMP:City 数值），省/直辖市/自治区 = 美学评分（XMP:State 数值），国家/地区 = 对焦状态（XMP:Country）
        city_raw = (
            rec.get("XMP:City") or rec.get("XMP-photoshop:City")
            or rec.get("IPTC:City") or ""
        )
        state_raw = (
            rec.get("XMP:State") or rec.get("XMP-photoshop:State")
            or rec.get("IPTC:Province-State") or ""
        )
        country_raw = (
            rec.get("XMP:Country")
            or rec.get("XMP-photoshop:Country")
            or rec.get("XMP-photoshop:Country-PrimaryLocationName")
            or rec.get("IPTC:Country-PrimaryLocationName") or ""
        )
        city = _format_optional_number(city_raw, "%06.2f")    # 锐度
        state = _format_optional_number(state_raw, "%05.2f") # 美学
        country = _focus_status_to_display(country_raw)      # 对焦状态 → 精焦/合焦/偏移/失焦
        shutter = _metadata_shutter_text(rec)
        aperture = _metadata_aperture_text(rec)
        iso = _metadata_iso_text(rec)
        focal_length = _metadata_focal_length_text(rec)
        camera_model = _metadata_camera_model_text(rec)
        lens_model = _metadata_lens_model_text(rec)
        capture_time = _metadata_capture_time_text(rec)
        sharpness = _metadata_sharpness_text(rec)
        aesthetic = _metadata_aesthetic_text(rec)
        focus_status = _metadata_focus_status_text(rec)
        focus_box = cls._build_focus_box_from_metadata(rec)
        burst_id = _parse_optional_int(_metadata_value_from_candidates(rec, "burst_id"))
        burst_position = _parse_optional_int(_metadata_value_from_candidates(rec, "burst_position"))

        meta = {
            "_metadata_revision": rec.get("_metadata_revision", 0),
            "title":   str(title).strip(),
            "comment": comment,
            "tags":    tags,
            "color":   str(color).strip(),
            "rating":  rating,
            "pick":    pick,
            "city":    city,
            "state":   state,
            "country": country,
            "shutter": shutter,
            "iso":     iso,
            "aperture": aperture,
            "focal_length": focal_length,
            "camera_model": camera_model,
            "lens_model": lens_model,
            "date_time_original": capture_time,
            "sharpness": sharpness,
            "aesthetic": aesthetic,
            "focus_status": focus_status,
            "focus_box_checked": True,
        }
        if "video_info" in rec:
            meta["video_info"] = rec["video_info"]
        if focus_box is not None:
            meta["focus_box"] = focus_box
        if burst_id is not None:
            meta["burst_id"] = burst_id
        if burst_position is not None:
            meta["burst_position"] = burst_position
        # 稀有度保留 0/null 和来源标记，重新加载不能恢复旧报告中的过期值。
        from app_common.bird_rarity import (
            RARITY_FIELD, IUCN_FIELD, RARITY_SOURCE_FIELD, RARITY_MISSING_FIELD, rarity_metadata,
        )
        rarity, category = rarity_metadata(rec)
        meta[RARITY_FIELD] = rarity
        meta[IUCN_FIELD] = category
        meta[RARITY_SOURCE_FIELD] = str(_metadata_value_from_candidates(rec, RARITY_SOURCE_FIELD) or "")
        meta[RARITY_MISSING_FIELD] = str(_metadata_value_from_candidates(rec, RARITY_MISSING_FIELD) or "")
        # 只传递已保存的拼音，缺失时由用户显式更新，不在选图路径查词表。
        from app_common.bird_pinyin import PINYIN_FIELD, PINYIN_SOURCE_FIELD, stored_pinyin
        meta[PINYIN_FIELD] = stored_pinyin(rec)
        meta[PINYIN_SOURCE_FIELD] = str(_metadata_value_from_candidates(rec, PINYIN_SOURCE_FIELD) or "")
        from app_common.shooting_location import LOCATION_FIELD, shooting_location
        meta[LOCATION_FIELD] = shooting_location(rec)
        # 逐只识别列表和坐标说明保留到缓存；选图/悬停无需同步读取 XMP。
        for key in ("birdid_individuals", "birdid_individuals_info"):
            value = _metadata_value_from_candidates(rec, f"XMP-superpicky:{key}", key)
            if value is not None:
                meta[key] = value
        meta.update(_bird_sharpness_browser_meta_fields(rec))
        return _sparse_browser_metadata(rec, meta) if rec.get("_metadata_complete") is False else meta

    def _resolve_focus_source_path(self, display_path: str) -> str:
        norm_display = os.path.normpath(display_path) if display_path else ""
        if not norm_display:
            return ""
        for candidate in self._focus_source_paths.get(norm_display, (norm_display,)):
            if os.path.isfile(candidate):
                return candidate
        return norm_display

    def _build_focus_cache_batch(self, chunk: list[str]) -> dict[str, dict]:
        """
        在批量元信息读取线程里顺手产出“文件内焦点缓存”。

        这里只处理可直接由文件 metadata 算出的尺寸无关焦点框；
        report.db 保底逻辑仍留给预览时按需处理，避免这里把 miss 提前写死。
        """
        ordered_source_paths: list[str] = []
        seen_paths: set[str] = set()
        for display_path in chunk or []:
            if self._stop_flag or self.isInterruptionRequested():
                return {}
            source_path = self._resolve_focus_source_path(display_path)
            if not source_path or not os.path.isfile(source_path):
                continue
            dedup_key = os.path.normcase(os.path.normpath(source_path))
            if dedup_key in seen_paths:
                continue
            seen_paths.add(dedup_key)
            ordered_source_paths.append(os.path.normpath(source_path))
        if not ordered_source_paths:
            return {}
        raw_focus_map = self._read_raw_embedded_focus_batch(ordered_source_paths)
        try:
            remaining_paths = [
                path
                for path in ordered_source_paths
                if os.path.normpath(path) not in raw_focus_map
            ]
            raw_map = read_batch_metadata(remaining_paths) if remaining_paths else {}
        except Exception as exc:
            _log.warning("[MetadataLoader._build_focus_cache_batch] read_batch_metadata failed: %s", exc)
            raw_map = {}
        focus_batch: dict[str, dict] = {}
        for source_path in ordered_source_paths:
            if self._stop_flag or self.isInterruptionRequested():
                return {}
            norm_source = os.path.normpath(source_path)
            raw = raw_focus_map.get(norm_source) or raw_map.get(norm_source) or raw_map.get(source_path)
            payload = self._build_focus_cache_payload(norm_source, raw)
            if payload is None:
                continue
            focus_batch[norm_source] = payload
        return focus_batch

    @staticmethod
    def _build_focus_cache_payload(source_path: str, raw: dict | None) -> dict | None:
        if not source_path or not isinstance(raw, dict) or not raw:
            return None
        try:
            camera_type = resolve_focus_camera_type_from_metadata(raw)
            # 这里的 1x1 只是兜底；真正的焦点坐标系尺寸优先从 metadata 宽高字段解析。
            focus_box = extract_focus_box_for_display(raw, 1, 1, camera_type=camera_type)
        except Exception:
            _log.exception("[MetadataLoader._build_focus_cache_payload] path=%r", source_path)
            return None
        if not focus_box:
            return None
        used_path = str(raw.get("SourceFile") or source_path).strip() or source_path
        return {
            "focus_box": focus_box,
            "used_path": os.path.normpath(used_path),
        }


# ── 图像文件列表面板 ───────────────────────────────────────────────────────────


__all__ = [name for name in globals() if not name.startswith('__')]
