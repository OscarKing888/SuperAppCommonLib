# -*- coding: utf-8 -*-
"""Thumbnail cache and background loading for app_common.file_browser."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from functools import cached_property
from weakref import WeakValueDictionary
from app_common.video import is_video
from app_common.file_browser._work_pool import VISIBLE, PREFETCH, PERSISTENT, BrowserPoolClosed
from app_common.file_browser._work_action import WorkerAction, ThumbnailAction, PersistentThumbnailAction
from app_common.file_browser._work_policy import WorkKind

from app_common.file_browser._browser_core import *


def _wake_on_completion(future, event):
    # 只捕获事件，不让 Future 长期持有整个 QThread 和目录快照。
    future.add_done_callback(lambda _: event.set())


def _compute_thumb_cache_max_bytes() -> int:
    """Budget for the thumbnail QImage memory cache.

    Hard cap: 16 GB.  On machines where physical RAM is detectable we also
    limit to 25 % of total RAM so the app doesn't starve the OS on small
    machines (e.g. 16 GB system → 4 GB cache; 64 GB system → 16 GB cache).
    """
    hard_cap = 16 * 1024 * 1024 * 1024
    total_ram = 0
    try:
        import psutil  # optional dependency
        total_ram = psutil.virtual_memory().total
    except Exception:
        pass
    if total_ram <= 0:
        try:
            # POSIX fallback (macOS / Linux)
            total_ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except Exception:
            pass
    if total_ram > 0:
        return min(hard_cap, int(total_ram * 0.25))
    return hard_cap


_THUMB_CACHE_MAX_BYTES_DEFAULT = _compute_thumb_cache_max_bytes()
_THUMB_MODEL_APPEND_BATCH_SIZE = 160
_THUMB_MODEL_APPEND_BUDGET_S = 0.008
# QListView 插入/删除行后先清空布局、下一轮事件再分批重排，期间视口绘制为空白。
# 行数不超过此值时改为立即同步重排（约 1µs/行），超过则保留 Qt 分批布局避免卡顿。
_THUMB_SYNC_LAYOUT_MAX_ROWS = 8000


class ThumbnailMemoryCache:
    """Thread-safe tier-aware thumbnail cache with O(1) LRU eviction.

    JPEG-like sources retain exact requested mip levels.  Other formats retain
    one largest-satisfied tier: it may serve later smaller requests, but never
    a larger request, and a later small decode cannot downgrade it.
    """

    def __init__(self, max_bytes: int | None = None) -> None:
        self._lock = threading.RLock()
        self._jpeg_mips: dict[tuple[str, int], QImage] = {}
        self._base_images: dict[str, tuple[int, QImage]] = {}
        self._bytes: int = 0
        self._max_bytes = int(
            _THUMB_CACHE_MAX_BYTES_DEFAULT if max_bytes is None else max_bytes
        )
        self._lru_keys: OrderedDict[tuple[str, object], None] = OrderedDict()
        self._generations: dict[str, int] = {}

    def generation(self, path: str) -> int:
        with self._lock:
            return self._generations.get(_thumb_cache_key(path), 0)

    def invalidate(self, paths) -> None:
        """只失效指定源图，并拒绝刷新前已经开始的解码写回。"""
        with self._lock:
            keys = {_thumb_cache_key(path) for path in paths}
            for key in keys:
                self._generations[key] = self._generations.get(key, 0) + 1
                entry = self._base_images.pop(key, None)
                if entry is not None:
                    self._bytes -= _qimage_num_bytes(entry[1])
                self._lru_keys.pop(self._lru_key_base(key), None)
            for key, tier in list(self._jpeg_mips):
                if key in keys:
                    image = self._jpeg_mips.pop((key, tier))
                    self._bytes -= _qimage_num_bytes(image)
                    self._lru_keys.pop(self._lru_key_jpeg(key, tier), None)

    def _lru_key_jpeg(self, cache_key: str, requested_size: int) -> tuple[str, tuple[str, int]]:
        return ("jpeg", (cache_key, int(requested_size)))

    def _lru_key_base(self, cache_key: str) -> tuple[str, str]:
        return ("base", cache_key)

    def _touch_lru(self, key: tuple[str, object]) -> None:
        self._lru_keys[key] = None
        self._lru_keys.move_to_end(key)

    def _evict_until_under_limit(self) -> None:
        while self._bytes > self._max_bytes and self._lru_keys:
            key, _unused = self._lru_keys.popitem(last=False)
            if key[0] == "jpeg":
                img = self._jpeg_mips.pop(key[1], None)
            else:
                entry = self._base_images.pop(key[1], None)
                img = entry[1] if entry is not None else None
            if img is not None and not img.isNull():
                self._bytes -= _qimage_num_bytes(img)

    def _store_image(self, bucket: dict, key, image: QImage) -> None:
        old = bucket.get(key)
        if old is not None:
            self._bytes -= _qimage_num_bytes(old)
        stored = image.copy()
        bucket[key] = stored
        self._bytes += _qimage_num_bytes(stored)

    def _is_jpeg_like(self, path: str) -> bool:
        return Path(path).suffix.lower() in _JPEG_MIP_EXTENSIONS

    def get(self, source_path: str, requested_size: int) -> QImage | None:
        cache_key = _thumb_cache_key(source_path)
        with self._lock:
            if self._is_jpeg_like(source_path):
                k = self._lru_key_jpeg(cache_key, requested_size)
                if k in self._lru_keys:
                    self._touch_lru(k)
                cached = self._jpeg_mips.get((cache_key, int(requested_size)))
                # 存入时已深拷贝成自有像素；读取返回隐式共享副本（写时复制、引用计数线程安全），
                # 调用方修改只会分离自己的副本，不再为每次命中复制整张缩略图。
                return QImage(cached) if cached is not None else None
            k = self._lru_key_base(cache_key)
            entry = self._base_images.get(cache_key)
            if entry is None:
                return None
            satisfied_tier, base = entry
            if int(requested_size) > int(satisfied_tier):
                return None
            if k in self._lru_keys:
                self._touch_lru(k)
            base = QImage(base)
        if base.isNull():
            return None
        if max(base.width(), base.height()) <= requested_size:
            return base
        return _scale_qimage_for_thumb(base, requested_size)

    def put(self, source_path: str, requested_size: int, image: QImage, *, generation: int | None = None) -> None:
        if image is None or image.isNull():
            return
        cache_key = _thumb_cache_key(source_path)
        with self._lock:
            if generation is not None and generation != self._generations.get(cache_key, 0):
                return
            if self._is_jpeg_like(source_path):
                jkey = (cache_key, int(requested_size))
                lru_k = self._lru_key_jpeg(cache_key, requested_size)
                self._store_image(self._jpeg_mips, jkey, image)
                self._touch_lru(lru_k)
            else:
                lru_k = self._lru_key_base(cache_key)
                existing = self._base_images.get(cache_key)
                existing_tier = int(existing[0]) if existing is not None else -1
                if existing is None or int(requested_size) >= existing_tier:
                    if existing is not None and not existing[1].isNull():
                        self._bytes -= _qimage_num_bytes(existing[1])
                    stored = image.copy()
                    self._base_images[cache_key] = (int(requested_size), stored)
                    self._bytes += _qimage_num_bytes(stored)
                self._touch_lru(lru_k)
            self._evict_until_under_limit()

    def evict_other_dirs(self, current_dir_norm: str) -> int:
        """Evict all cached QImage entries whose file path does NOT belong to
        current_dir_norm (or any of its subdirectories).

        Called on every directory switch to implement folder-level FIFO eviction:
        the moment the user navigates away from a folder its cached thumbnails
        are freed, regardless of LRU age.  Within the new/current folder the
        existing byte-limit LRU eviction continues normally.

        current_dir_norm must be the same normalised absolute path that
        _thumb_cache_key() / _path_key() would produce for the directory.

        Returns the number of bytes freed.
        """
        # Filesystem roots already end with a separator; keep their cache entries.
        prefix = current_dir_norm if current_dir_norm.endswith(os.sep) else current_dir_norm + os.sep
        freed = 0
        with self._lock:
            # Collect stale LRU keys in one pass before mutating the dicts.
            stale = [
                lru_k for lru_k in tuple(self._lru_keys)
                if not (lru_k[1][0] if lru_k[0] == "jpeg" else lru_k[1]).startswith(prefix)
            ]
            for lru_k in stale:
                if lru_k[0] == "jpeg":
                    img = self._jpeg_mips.pop(lru_k[1], None)
                else:
                    entry = self._base_images.pop(lru_k[1], None)
                    img = entry[1] if entry is not None else None
                self._lru_keys.pop(lru_k, None)
                if img is not None and not img.isNull():
                    nb = _qimage_num_bytes(img)
                    self._bytes -= nb
                    freed += nb
        return freed

    def clear(self) -> dict[str, int]:
        with self._lock:
            stats = self.stats()
            self._jpeg_mips.clear()
            self._base_images.clear()
            self._lru_keys.clear()
            self._bytes = 0
        return stats

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "jpeg_levels": len(self._jpeg_mips),
                "base_images": len(self._base_images),
                "entries": len(self._jpeg_mips) + len(self._base_images),
                "bytes": int(self._bytes),
                "max_bytes": self._max_bytes,
            }


class ThumbnailLoader(QThread):
    """Background thumbnail loader with a priority queue and internal worker pool.

    Priority levels:
      PRIORITY_VISIBLE  (0) – currently visible items; processed first.
      PRIORITY_PREFETCH (1) – nearby but not yet visible; processed when idle.

    Thread-safety contract
    ----------------------
    ``enqueue()`` and ``promote()`` may be called from the main thread at any
    time, including while ``run()`` is executing.  The internal lock serialises
    mutations to the queued/loaded sets.  ``run()`` polls the priority queue
    with a short timeout so newly injected high-priority items are picked up
    within one batch cycle (≤ max_workers completions).
    """

    thumbnail_ready = pyqtSignal(int, str, object)  # (request_token, path, QImage)

    PRIORITY_VISIBLE  = 0  # noqa: E221
    PRIORITY_PREFETCH = 1

    def __init__(
        self,
        size: int,
        request_token: int,
        report_cache: dict | None = None,
        current_dir: str | None = None,
        thumb_cache: ThumbnailMemoryCache | None = None,
        parent=None,
        work_pool=None,
        fast_cache_check: bool = False,
    ) -> None:
        super().__init__(parent)
        self._size = int(size)
        self._request_token = int(request_token)
        self._report_cache = report_cache or {}
        self._current_dir = current_dir or ""
        self._work_pool = work_pool
        self._thumb_cache = thumb_cache
        self._fast_cache_check = bool(fast_cache_check)
        self._stop_flag = False
        self._executor: _futures.ThreadPoolExecutor | None = None
        self._max_workers = _thumbnail_loader_worker_count()
        if work_pool is not None:
            self._max_workers = work_pool.max_workers
        self._batch_size = _thumbnail_loader_batch_size(self._max_workers)

        # Priority queue: items are (priority, seq, path)
        self._task_queue: _queue.PriorityQueue = _queue.PriorityQueue()
        self._queued:  set[str] = set()   # paths currently sitting in the queue
        self._loaded:  set[str] = set()   # paths already submitted to executor
        self._desired_paths: set[str] = set()
        self._visible_paths: set[str] = set()
        self._seq = 0                      # monotonic counter for stable FIFO within same priority
        self._queue_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._profile_lock = threading.Lock()
        self._profile_enabled = _thumb_profile_enabled()
        self._profile_started_at = _time.perf_counter()
        self._profile_enqueued_visible = 0
        self._profile_enqueued_prefetch = 0
        self._profile_promoted = 0
        self._profile_batches = 0
        self._profile_submitted = 0
        self._profile_completed = 0
        self._profile_memory_hits = 0
        self._profile_disk_hits = 0
        self._profile_progressive_paths = 0
        self._profile_single_shot_paths = 0
        self._profile_frames_emitted = 0
        self._profile_decode_total_s = 0.0
        self._profile_decode_max_s = 0.0
        self._profile_decode_max_path = ""

    # ── Public API (thread-safe) ─────────────────────────────────────────────

    def _profile_record_decode(
        self,
        path: str,
        *,
        elapsed_s: float,
        frames_emitted: int,
        memory_hit: bool = False,
        disk_hit: bool = False,
        progressive: bool = False,
        single_shot: bool = False,
    ) -> None:
        if not self._profile_enabled:
            return
        _record_thumb_bottleneck_sample("decode_ms", elapsed_s * 1000.0)
        with self._profile_lock:
            self._profile_completed += 1
            self._profile_frames_emitted += max(0, int(frames_emitted))
            self._profile_decode_total_s += max(0.0, float(elapsed_s))
            if elapsed_s > self._profile_decode_max_s:
                self._profile_decode_max_s = float(elapsed_s)
                self._profile_decode_max_path = path
            if memory_hit:
                self._profile_memory_hits += 1
            if disk_hit:
                self._profile_disk_hits += 1
            if progressive:
                self._profile_progressive_paths += 1
            if single_shot:
                self._profile_single_shot_paths += 1

    def profile_snapshot(self) -> dict[str, object]:
        with self._queue_lock:
            queue_size = int(self._task_queue.qsize())
            queued_count = len(self._queued)
            loaded_count = len(self._loaded)
        with self._profile_lock:
            return {
                "started_at": self._profile_started_at,
                "queue_size": queue_size,
                "queued_count": queued_count,
                "loaded_count": loaded_count,
                "enqueued_visible": self._profile_enqueued_visible,
                "enqueued_prefetch": self._profile_enqueued_prefetch,
                "promoted": self._profile_promoted,
                "batches": self._profile_batches,
                "submitted": self._profile_submitted,
                "completed": self._profile_completed,
                "memory_hits": self._profile_memory_hits,
                "disk_hits": self._profile_disk_hits,
                "progressive_paths": self._profile_progressive_paths,
                "single_shot_paths": self._profile_single_shot_paths,
                "frames_emitted": self._profile_frames_emitted,
                "decode_total_s": self._profile_decode_total_s,
                "decode_max_s": self._profile_decode_max_s,
                "decode_max_path": self._profile_decode_max_path,
            }

    @staticmethod
    def _normalize_unique_paths(paths: list[str] | None) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for path in paths or []:
            if not path:
                continue
            norm = os.path.normpath(path)
            if norm in seen:
                continue
            seen.add(norm)
            result.append(norm)
        return result

    def set_desired_paths(
        self,
        visible_paths: list[str] | None = None,
        prefetch_paths: list[str] | None = None,
    ) -> None:
        visible = set(self._normalize_unique_paths(visible_paths))
        desired = visible.union(self._normalize_unique_paths(prefetch_paths))
        with self._queue_lock:
            self._visible_paths = visible
            self._desired_paths = desired
        self._wake_event.set()

    def replace_pending(
        self,
        visible_paths: list[str] | None = None,
        prefetch_paths: list[str] | None = None,
    ) -> int:
        visible_norms = self._normalize_unique_paths(visible_paths)
        visible_set = set(visible_norms)
        prefetch_norms = [
            norm
            for norm in self._normalize_unique_paths(prefetch_paths)
            if norm not in visible_set
        ]
        desired = set(visible_norms)
        desired.update(prefetch_norms)

        replaced = 0
        with self._queue_lock:
            self._task_queue = _queue.PriorityQueue()
            self._visible_paths = visible_set
            self._queued.clear()
            self._desired_paths = desired
            for norm in visible_norms:
                if norm in self._loaded:
                    continue
                self._seq += 1
                self._task_queue.put_nowait((self.PRIORITY_VISIBLE, self._seq, norm))
                self._queued.add(norm)
                replaced += 1
            for norm in prefetch_norms:
                if norm in self._loaded or norm in self._queued:
                    continue
                self._seq += 1
                self._task_queue.put_nowait((self.PRIORITY_PREFETCH, self._seq, norm))
                self._queued.add(norm)
                replaced += 1
        self._wake_event.set()
        return replaced

    def wants_path(self, path: str) -> bool:
        norm = os.path.normpath(path)
        with self._queue_lock:
            return norm in self._desired_paths

    def _resolve_load_target_path(self, path: str) -> str:
        norm_path = os.path.normpath(path)
        # 小档不能登记成大档命中，否则提高尺寸后会一直复用模糊的小图。
        sizes = [size for size in _effective_persistent_thumb_cache_sizes(self._size) if size >= self._size]
        if self._fast_cache_check:
            cached = _existing_persistent_thumb_cache_path_for_file(
                norm_path, self._current_dir, requested_size=self._size,
                candidate_sizes=sizes,
                selected_dir=self._current_dir, existence_only=True,
            )
            return cached or _resolve_thumb_source_path(norm_path, self._report_cache, self._current_dir)
        source_path = _resolve_thumb_source_path(norm_path, self._report_cache, self._current_dir)
        source_stamp = _thumb_source_stamp(norm_path, source_path)
        persistent_path = _existing_persistent_thumb_cache_path_for_file(
            norm_path,
            self._current_dir,
            requested_size=self._size,
            source_stamp=source_stamp,
            candidate_sizes=sizes,
            selected_dir=self._current_dir,
        )
        if persistent_path:
            return persistent_path
        return source_path

    def enqueue(self, paths: list[str], priority: int = PRIORITY_VISIBLE) -> int:
        """Add *paths* to the priority queue at *priority*.

        Paths that are already loaded or already sitting in the queue are
        skipped (no duplicates).  Returns the number of newly enqueued paths.
        """
        added = 0
        with self._queue_lock:
            for path in paths:
                norm = os.path.normpath(path)
                if priority == self.PRIORITY_VISIBLE:
                    self._visible_paths.add(norm)
                if norm in self._loaded or norm in self._queued:
                    continue
                self._seq += 1
                self._task_queue.put_nowait((priority, self._seq, norm))
                self._queued.add(norm)
                self._desired_paths.add(norm)
                added += 1
        if self._profile_enabled and added > 0:
            with self._profile_lock:
                if int(priority) == int(self.PRIORITY_VISIBLE):
                    self._profile_enqueued_visible += added
                else:
                    self._profile_enqueued_prefetch += added
        self._wake_event.set()
        return added

    def promote(self, paths: list[str]) -> int:
        """Re-queue *paths* at ``PRIORITY_VISIBLE`` regardless of current state.

        If a path is already loaded it is skipped.  If it is already in the
        queue at a lower priority a second entry at priority 0 is inserted;
        the original lower-priority entry will be discarded when dequeued
        (detected via the ``_loaded`` set).  Returns the number of entries
        inserted.
        """
        promoted = 0
        with self._queue_lock:
            for path in paths:
                norm = os.path.normpath(path)
                self._desired_paths.add(norm)
                if norm in self._visible_paths and norm in self._queued:
                    continue
                self._visible_paths.add(norm)
                if norm in self._loaded:
                    continue
                self._seq += 1
                self._task_queue.put_nowait((self.PRIORITY_VISIBLE, self._seq, norm))
                self._queued.add(norm)  # idempotent; may already be present
                promoted += 1
        if self._profile_enabled and promoted > 0:
            with self._profile_lock:
                self._profile_promoted += promoted
        self._wake_event.set()
        return promoted

    def stop(self) -> None:
        self._stop_flag = True
        self.requestInterruption()
        with self._queue_lock:
            self._desired_paths.clear()
        self._wake_event.set()
        if self._work_pool is not None:
            self._work_pool.cancel_pending()

    def _load_single(self, path: str, emit_fn, *, allow_progressive: bool) -> None:
        """Decode one image progressively, calling emit_fn(path, QImage) for every
        available frame — coarse frames first, final high-quality frame last.

        emit_fn is called from the thread-pool worker thread.  Qt cross-thread
        signal delivery (queued connection) makes this safe: each call posts a
        QMetaCallEvent to the main thread's event loop instead of invoking the
        slot directly.

        Progressive pipeline for JPEG / RAW:
          1. Memory cache hit  → emit once, done (fastest path).
          2. Disk cache hit    → emit once, populate memory cache, done.
          3. Progressive feed  → emit BILINEAR intermediate frames as libjpeg
                                  decodes successive JPEG scans, then emit the
                                  final LANCZOS frame; cache that final frame.
        Non-JPEG / non-RAW falls back to a single-shot load.
        """
        path_to_load = os.path.normpath(path)
        load_started_at = _time.perf_counter()
        emitted_frames = 0

        def stopped() -> bool:
            return self._stop_flag or self.isInterruptionRequested()

        def safe_emit(qimg: QImage) -> None:
            nonlocal emitted_frames
            if not stopped() and not qimg.isNull() and self.wants_path(path_to_load):
                emitted_frames += 1
                emit_fn(self._request_token, path_to_load, qimg)

        if stopped():
            return

        cache = self._thumb_cache
        generation = cache.generation(path_to_load) if cache is not None else None
        load_size = self._size

        # ── 1. Memory cache ──────────────────────────────────────────────────
        if cache is not None:
            cached = cache.get(path_to_load, load_size)
            if cached is not None and not cached.isNull():
                safe_emit(cached)
                self._profile_record_decode(
                    path_to_load,
                    elapsed_s=_time.perf_counter() - load_started_at,
                    frames_emitted=emitted_frames,
                    memory_hit=True,
                )
                return

        load_target_path = self._resolve_load_target_path(path_to_load)
        if stopped():
            return
        ext = Path(load_target_path).suffix.lower()

        if self._fast_cache_check and load_target_path.endswith('.thumb.jpg'):
            # 持久缩略图已经是可显示 JPEG，不再把它当源图生成第二份哈希缓存。
            qimg = QImage(load_target_path)
            if not qimg.isNull():
                qimg = _scale_qimage_for_thumb(qimg, load_size)
                if cache is not None:
                    cache.put(path_to_load, load_size, qimg, generation=generation)
                safe_emit(qimg)
                self._profile_record_decode(
                    path_to_load, elapsed_s=_time.perf_counter() - load_started_at,
                    frames_emitted=emitted_frames, disk_hit=True,
                )
                return
            # 文件存在但不可解码时保留缓存，用户可用“刷新缩略图”主动重建。
            return

        # ── 2. JPEG / RAW: disk cache then progressive pipeline ──────────────
        if allow_progressive and (ext in thumb_stream._JPEG_EXTENSIONS or ext in thumb_stream._RAW_EXTENSIONS):
            try:
                mtime = os.path.getmtime(load_target_path)
            except Exception:
                mtime = 0.0

            disk_img = _read_thumb_from_disk_cache(load_target_path, mtime, load_size, self._current_dir)
            if disk_img is not None and not disk_img.isNull():
                if cache is not None:
                    cache.put(path_to_load, load_size, disk_img, generation=generation)
                safe_emit(disk_img)
                self._profile_record_decode(
                    path_to_load,
                    elapsed_s=_time.perf_counter() - load_started_at,
                    frames_emitted=emitted_frames,
                    disk_hit=True,
                )
                return

            # Progressive decode – emit each frame as it arrives
            final_qimg: QImage | None = None
            for rgb_result in thumb_stream.iter_thumbnail_rgb_progressive(
                load_target_path, load_size, stopped
            ):
                if stopped():
                    return
                data, w, h = rgb_result
                qimg = _rgb_bytes_to_qimage(data, w, h)
                safe_emit(qimg)
                final_qimg = qimg

            if final_qimg is not None and not final_qimg.isNull():
                if cache is not None:
                    cache.put(path_to_load, load_size, final_qimg, generation=generation)
                cache_path = _thumb_disk_cache_path(load_target_path, mtime, load_size, self._current_dir)
                _schedule_thumb_disk_cache_write(cache_path, final_qimg)
                self._profile_record_decode(
                    path_to_load,
                    elapsed_s=_time.perf_counter() - load_started_at,
                    frames_emitted=emitted_frames,
                    progressive=True,
                )

        # 预取和非渐进格式只查一次磁盘缓存，由单次解码入口统一处理。
        else:
            if is_video(load_target_path):
                qimg = _load_thumbnail_image(load_target_path, load_size, self._current_dir, cancelled=stopped)
            else:
                qimg = _load_thumbnail_image(load_target_path, load_size, self._current_dir)
            if qimg is None or qimg.isNull() or stopped():
                return
            if cache is not None:
                cache.put(path_to_load, load_size, qimg, generation=generation)
                cached = cache.get(path_to_load, load_size)
                if cached is not None and not cached.isNull():
                    qimg = cached
            safe_emit(qimg)
            self._profile_record_decode(
                path_to_load,
                elapsed_s=_time.perf_counter() - load_started_at,
                frames_emitted=emitted_frames,
                single_shot=True,
            )

    def _run_shared(self):
        pending = {}
        producer = None
        def stopped():
            return self._stop_flag or self.isInterruptionRequested()
        try:
            producer = self._work_pool.begin_producer(WorkKind.THUMBNAIL)
            while not stopped():
                # 先清事件再看状态，完成和视口变化即使发生在 wait 前也不会漏掉。
                self._wake_event.clear()
                for future, (priority, path) in list(pending.items()):
                    with self._queue_lock:
                        desired_priority = self.PRIORITY_VISIBLE if path in self._visible_paths else self.PRIORITY_PREFETCH
                    if priority != desired_priority:
                        self._work_pool.reprioritize(future, VISIBLE if desired_priority == self.PRIORITY_VISIBLE else PREFETCH)
                        priority = desired_priority
                        pending[future] = (priority, path)
                    if not future.done():
                        # 未开始的预取让位给刚进入视口的图片；运行中的解码不强杀。
                        with self._queue_lock:
                            has_visible = bool(self._task_queue.queue and self._task_queue.queue[0][0] == self.PRIORITY_VISIBLE)
                        if not future.running() and (not self.wants_path(path) or (priority != self.PRIORITY_VISIBLE and has_visible)):
                            self._work_pool.cancel(future)
                    if not future.done():
                        continue
                    pending.pop(future)
                    with self._queue_lock:
                        # 连续滚动时只保留在途路径。已完成的图片可能已从视图或内存淘汰，
                        # 再次滚回时不能被本轮历史记录永久挡住。
                        self._loaded.discard(path)
                        if future.cancelled() and path in self._desired_paths and path not in self._queued:
                            priority = self.PRIORITY_VISIBLE if path in self._visible_paths else self.PRIORITY_PREFETCH
                            self._seq += 1
                            self._task_queue.put_nowait((priority, self._seq, path))
                            self._queued.add(path)
                    if not future.cancelled():
                        try:
                            future.result()
                        except Exception:
                            _log.exception('[thumbnail.pool] decode failed path=%r', path)
                while len(pending) < self._max_workers and not stopped():
                    with self._queue_lock:
                        try:
                            priority, _, path = self._task_queue.get_nowait()
                        except _queue.Empty:
                            break
                        if path not in self._queued:
                            continue  # promote 提升优先级后留下的旧预取条目。
                        self._queued.discard(path)
                        if path in self._loaded or path not in self._desired_paths:
                            continue
                        self._loaded.add(path)
                    future = self._work_pool.submit_action(
                        ThumbnailAction(self._load_single, path, self.thumbnail_ready.emit,
                                        allow_progressive=priority == self.PRIORITY_VISIBLE,
                                        cancelled=lambda p=path: stopped() or not self.wants_path(p)),
                        kind=WorkKind.THUMBNAIL,
                        priority=VISIBLE if priority == self.PRIORITY_VISIBLE else PREFETCH)
                    pending[future] = (priority, path)
                    _wake_on_completion(future, self._wake_event)
                if not pending:
                    if self._task_queue.empty():
                        break
                elif not stopped():
                    self._wake_event.wait()
        except BrowserPoolClosed:
            self._stop_flag = True
        finally:
            for future in pending:
                self._work_pool.cancel(future)
            _futures.wait(pending)
            self._work_pool.end_producer(WorkKind.THUMBNAIL, producer)

    def run(self) -> None:
        if self._work_pool is not None:
            self._run_shared()
            return
        if self._task_queue.empty():
            return
        if self._profile_enabled:
            _log.info(
                "[THUMB_PROFILE][loader.start] token=%s size=%s workers=%s batch=%s initial_queue=%s",
                self._request_token,
                self._size,
                self._max_workers,
                self._batch_size,
                int(self._task_queue.qsize()),
            )
        else:
            _log.debug(
                "[ThumbnailLoader.run] START size=%s workers=%s batch=%s",
                self._size,
                self._max_workers,
                self._batch_size,
            )
        executor = _futures.ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="thumb",
        )
        self._executor = executor
        # emit_fn is called from pool-worker threads; Qt queued-connection
        # delivery is thread-safe and routes each call to the main event loop.
        emit_fn = self.thumbnail_ready.emit

        try:
            while not self._stop_flag and not self.isInterruptionRequested():
                # ── Drain priority queue into one batch ──────────────────────
                # We submit max_workers items at a time so that new high-priority
                # items injected via promote() can jump ahead after each batch.
                batch: list[tuple[int, str]] = []
                while len(batch) < self._max_workers:
                    with self._queue_lock:
                        if len(batch) >= self._batch_size:
                            break
                        try:
                            priority, _, path = self._task_queue.get_nowait()
                        except _queue.Empty:
                            break
                        self._queued.discard(path)
                        if path in self._loaded:
                            continue  # duplicate from promote(); skip
                        self._loaded.add(path)
                    batch.append((priority, path))

                if not batch:
                    # Queue is empty; wait briefly for newly injected items.
                    _time.sleep(0.05)
                    if self._task_queue.empty():
                        break
                    continue
                if self._profile_enabled:
                    with self._profile_lock:
                        self._profile_batches += 1

                # ── Submit batch to thread-pool workers ──────────────────────
                future_map: dict[_futures.Future, str] = {}
                for priority, path in batch:
                    if self._stop_flag or self.isInterruptionRequested():
                        break
                    try:
                        f = executor.submit(
                            self._load_single,
                            path,
                            emit_fn,
                            allow_progressive=(priority == self.PRIORITY_VISIBLE),
                        )
                        future_map[f] = path
                        if self._profile_enabled:
                            with self._profile_lock:
                                self._profile_submitted += 1
                    except RuntimeError as e:
                        _log.info("[ThumbnailLoader.run] submit stopped path=%r: %s", path, e)
                        break

                # ── Wait for this batch before taking the next ───────────────
                # Waiting (rather than fire-and-forget) lets the priority queue
                # be checked again after each batch, so newly-visible items
                # injected via promote() are processed in the next iteration.
                for f in _futures.as_completed(future_map):
                    if self._stop_flag or self.isInterruptionRequested():
                        break
                    try:
                        f.result()
                    except Exception as e:
                        _log.warning(
                            "[ThumbnailLoader.run] failed path=%r: %s",
                            future_map[f], e,
                        )

        finally:
            if self._profile_enabled:
                snap = self.profile_snapshot()
                elapsed_s = max(0.001, _time.perf_counter() - self._profile_started_at)
                avg_decode_ms = 1000.0 * float(snap.get("decode_total_s", 0.0)) / max(1, int(snap.get("completed", 0)))
                _log.info(
                    "[THUMB_PROFILE][loader.end] token=%s elapsed=%.2fs visible=%s prefetch=%s promoted=%s batches=%s submitted=%s completed=%s queue=%s mem_hit=%s disk_hit=%s progressive=%s single=%s frames=%s avg_decode=%.1fms max_decode=%.1fms max_path=%r",
                    self._request_token,
                    elapsed_s,
                    snap.get("enqueued_visible", 0),
                    snap.get("enqueued_prefetch", 0),
                    snap.get("promoted", 0),
                    snap.get("batches", 0),
                    snap.get("submitted", 0),
                    snap.get("completed", 0),
                    snap.get("queue_size", 0),
                    snap.get("memory_hits", 0),
                    snap.get("disk_hits", 0),
                    snap.get("progressive_paths", 0),
                    snap.get("single_shot_paths", 0),
                    snap.get("frames_emitted", 0),
                    avg_decode_ms,
                    1000.0 * float(snap.get("decode_max_s", 0.0)),
                    snap.get("decode_max_path", ""),
                )
            try:
                executor.shutdown(wait=True, cancel_futures=True)
            except Exception:
                pass
            self._executor = None
            _log.debug("[ThumbnailLoader.run] END")


_PersistentThumbKey = tuple[str, str, str, tuple[int, ...], int]


def _thumb_input_versions(source: str, target: str) -> dict[str, tuple]:
    """原图和实际解码文件各查一次。保留浮点时间供旧哈希键使用，额外字段用于识别替换。"""
    versions = {}
    for path in dict.fromkeys((source, target)):
        try:
            st = os.stat(path)
        except OSError:
            continue
        versions[path] = (st.st_mtime, st.st_mtime_ns, st.st_size, st.st_dev, st.st_ino, st.st_ctime_ns)
    return versions


@dataclass(frozen=True)
class PersistentThumbCacheTask:
    source_path: str
    current_dir: str
    report_cache: dict
    report_root_dir: str
    sizes: tuple[int, ...]
    fast_cache_check: bool = False
    refresh_id: int = 0
    refresh_source_path: str = ""

    @cached_property
    def key(self) -> _PersistentThumbKey:
        return (
            _path_key(self.source_path),
            _path_key(self.current_dir),
            _path_key(self.report_root_dir),
            tuple(int(size) for size in self.sizes),
            self.refresh_id,
        )


@dataclass
class PersistentThumbPlan:
    tasks: list[PersistentThumbCacheTask] = field(default_factory=list)
    scope_dirs: list[str] = field(default_factory=list)
    missing_count: int = 0


class PersistentThumbnailPlanAction(WorkerAction):
    """在共享池内查找缓存目录、报告根目录并准备各张照片的任务。"""

    def __init__(self, paths, current_dir, *, report_cache, sizes, fast_cache_check):
        self.cancel_event = threading.Event()
        super().__init__(cancelled=self.cancel_event.is_set)
        self.paths = tuple(paths)
        self.current_dir = current_dir
        self.report_cache = report_cache
        self.sizes = tuple(sizes)
        self.fast_cache_check = fast_cache_check

    def execute(self):
        return PersistentThumbCacheWorker.prepare_plan(
            self.paths, self.current_dir, report_cache=self.report_cache, sizes=self.sizes,
            fast_cache_check=self.fast_cache_check, cancelled=self.is_cancelled,
        )


class PersistentThumbCacheWorker(QThread):
    """Build restart-persistent preview thumbnails from an appendable priority queue."""

    progress_updated = pyqtSignal(int, int, int, int, int, str)
    finished_summary = pyqtSignal(int, int, int, int, int)
    thumbnail_refreshed = pyqtSignal(str, bool)

    def __init__(
        self,
        paths: list[str],
        current_dir: str,
        *,
        report_cache: dict | None = None,
        sizes: list[int] | tuple[int, ...] | None = None,
        worker_count: int | None = None,
        parent=None,
        work_pool=None,
        fast_cache_check: bool = False,
    ) -> None:
        super().__init__(parent)
        self._work_pool = work_pool
        self._fast_cache_check = bool(fast_cache_check)
        self._source_locks = WeakValueDictionary()
        self._refresh_serial = 0
        self._latest_refresh: dict[str, int] = {}
        self._task_queue: _queue.PriorityQueue = _queue.PriorityQueue()
        self._queue_lock = threading.RLock()
        self._wake_event = threading.Event()
        self._seq = 0
        self._inflight: dict[_PersistentThumbKey, PersistentThumbCacheTask] = {}
        self._completed_results: dict[_PersistentThumbKey, tuple[int, int, int]] = {}
        self._focus_keys: set[_PersistentThumbKey] = set()
        self._focus_done_keys: set[_PersistentThumbKey] = set()
        self._focus_generated = 0
        self._focus_skipped = 0
        self._focus_failed = 0
        self._focus_current_path = ""
        self._worker_count = max(1, int(worker_count or _persistent_thumb_cache_worker_count()))
        if work_pool is not None:
            self._worker_count = work_pool.max_workers
        self._stop_event = threading.Event()
        self.enqueue_paths(
            paths,
            current_dir,
            report_cache=report_cache,
            sizes=sizes,
            priority=0,
            replace_focus=True,
        )

    def stop(self) -> None:
        self._stop_event.set()
        self.requestInterruption()
        if self._work_pool is not None:
            self._work_pool.cancel_pending()

    def requestInterruption(self) -> None:
        # Qt 的中断标记不会唤醒 Python Event，空闲的常驻协调器也必须及时退出。
        super().requestInterruption()
        self._wake_event.set()

    @staticmethod
    def _normalize_sizes(sizes: list[int] | tuple[int, ...] | None) -> tuple[int, ...]:
        normalized_sizes = sorted(
            {
                int(size)
                for size in (sizes or _persistent_thumb_cache_sizes())
                if int(size) in _THUMB_SIZE_STEPS
            }
        )
        return tuple(normalized_sizes or _persistent_thumb_cache_sizes())

    @staticmethod
    def _build_tasks(paths, current_dir, **options) -> list[PersistentThumbCacheTask]:
        return PersistentThumbCacheWorker.prepare_plan(paths, current_dir, **options).tasks

    @staticmethod
    def prepare_plan(
        paths: list[str] | tuple[str, ...] | None,
        current_dir: str,
        *,
        report_cache: dict | None,
        sizes: list[int] | tuple[int, ...] | None,
        allow_local_cache: bool = False,
        fast_cache_check: bool = False,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> PersistentThumbPlan:
        current_dir_norm = os.path.normpath(current_dir) if current_dir else ""
        sizes_tuple = PersistentThumbCacheWorker._normalize_sizes(sizes)
        cache = report_cache or {}
        plan = PersistentThumbPlan()
        seen: set[_PersistentThumbKey] = set()
        scopes, report_roots = {}, {}
        seen_scopes = set()
        for source_path in ThumbnailLoader._normalize_unique_paths(paths or []):
            if cancelled():
                return PersistentThumbPlan()
            directory = os.path.dirname(source_path)
            # 缓存目录和报告根目录的查找规则不同，只在本批内分别按目录复用。
            if not allow_local_cache and current_dir_norm:
                if directory not in scopes:
                    scope = _find_cache_superpicky_dir_for_file(source_path, current_dir_norm)
                    scopes[directory] = scope
                    if scope and _path_key(scope) not in seen_scopes:
                        seen_scopes.add(_path_key(scope))
                        plan.scope_dirs.append(scope)
                if not scopes[directory]:
                    plan.missing_count += 1
                    continue
            report_row = _report_row_from_cache_for_path(source_path, cache)
            report_root_dir = ""
            report_cache_for_task = cache
            if isinstance(report_row, dict):
                report_root_dir = str(report_row.get("_report_root_dir") or "").strip()
                report_cache_for_task = {Path(source_path).stem: report_row}
            if not report_root_dir:
                if directory not in report_roots:
                    report_roots[directory] = _report_root_dir_for_file(source_path, current_dir_norm)
                report_root_dir = report_roots[directory]
            task = PersistentThumbCacheTask(
                source_path=os.path.normpath(source_path),
                current_dir=current_dir_norm,
                report_cache=report_cache_for_task,
                report_root_dir=os.path.normpath(report_root_dir) if report_root_dir else current_dir_norm,
                sizes=sizes_tuple,
                fast_cache_check=fast_cache_check,
            )
            if task.key in seen:
                continue
            seen.add(task.key)
            plan.tasks.append(task)
        return plan

    def enqueue_paths(
        self,
        paths: list[str] | None,
        current_dir: str,
        *,
        report_cache: dict | None = None,
        sizes: list[int] | tuple[int, ...] | None = None,
        priority: int = 1,
        replace_focus: bool = False,
        force_refresh: bool = False,
        source_paths: dict[str, str] | None = None,
    ) -> int:
        tasks = self._build_tasks(
            paths,
            current_dir,
            report_cache=report_cache,
            sizes=sizes,
            allow_local_cache=force_refresh,
            fast_cache_check=self._fast_cache_check,
        )
        return self.enqueue_tasks(tasks, priority=priority, replace_focus=replace_focus,
                                  force_refresh=force_refresh, source_paths=source_paths)

    def enqueue_tasks(self, tasks, *, priority, replace_focus=False, force_refresh=False, source_paths=None):
        """提交已准备的任务。共享池模式在此只更新队列，不访问照片所在的磁盘。"""
        with self._queue_lock:
            if force_refresh:
                self._refresh_serial += 1
                tasks = [replace(
                    task, refresh_id=self._refresh_serial,
                    refresh_source_path=(source_paths or {}).get(task.source_path, task.source_path),
                ) for task in tasks]
                for task in tasks:
                    self._latest_refresh[task.key[0]] = task.refresh_id
            if replace_focus:
                self._focus_keys = {task.key for task in tasks}
                if self._work_pool is not None:
                    # 移除过期的后台队列及统计，不打断手动刷新。用任务身份区分
                    # A → B → A 的两次同名请求，旧 Future 不能结算新一轮进度。
                    queued = self._task_queue
                    self._task_queue = _queue.PriorityQueue()
                    for entry in queued.queue:
                        if entry[2].refresh_id and not self._refresh_is_obsolete(entry[2]):
                            self._task_queue.put_nowait(entry)
                    self._inflight = {key: task for key, task in self._inflight.items()
                                      if task.refresh_id or key in self._focus_keys}
                    self._completed_results = {key: value for key, value in self._completed_results.items()
                                               if key in self._focus_keys and not value[2]}
                self._rebuild_focus_counters_locked()
            elif force_refresh:
                # 显式刷新追加到当前进度，不取消同目录尚未完成的自动任务。
                source_keys = {_path_key(task.source_path) for task in tasks}
                self._focus_keys = {key for key in self._focus_keys if not (key[-1] and key[0] in source_keys)}
                self._focus_keys.update(task.key for task in tasks)
                self._rebuild_focus_counters_locked()
            added = 0
            for task in tasks:
                if task.key in self._completed_results or task.key in self._inflight:
                    continue
                self._seq += 1
                self._task_queue.put_nowait((int(priority), self._seq, task))
                added += 1
            if added or replace_focus:
                self._wake_event.set()
            done, total, generated, skipped, failed, current_path = self._focus_snapshot_locked()
        self.progress_updated.emit(done, total, generated, skipped, failed, current_path)
        return added

    def _rebuild_focus_counters_locked(self) -> None:
        self._focus_done_keys = set()
        self._focus_generated = 0
        self._focus_skipped = 0
        self._focus_failed = 0
        self._focus_current_path = ""
        for key in self._focus_keys:
            result = self._completed_results.get(key)
            if result is None:
                continue
            generated, skipped, failed = result
            self._focus_done_keys.add(key)
            self._focus_generated += int(generated)
            self._focus_skipped += int(skipped)
            self._focus_failed += int(failed)

    def _focus_snapshot_locked(self) -> tuple[int, int, int, int, int, str]:
        return (
            len(self._focus_done_keys),
            len(self._focus_keys),
            self._focus_generated,
            self._focus_skipped,
            self._focus_failed,
            self._focus_current_path,
        )

    def focus_snapshot(self):
        with self._queue_lock:
            return self._focus_snapshot_locked()

    def _pop_next_task_locked(self) -> PersistentThumbCacheTask | None:
        while True:
            try:
                _priority, _seq, task = self._task_queue.get_nowait()
            except _queue.Empty:
                return None
            if task.key in self._completed_results or task.key in self._inflight:
                continue
            self._inflight[task.key] = task
            return task

    @staticmethod
    def _process_task(task: PersistentThumbCacheTask, stop_event: threading.Event) -> tuple[str, int, int, int]:
        source_path = task.source_path
        if stop_event.is_set():
            return source_path, 0, 0, 1
        # 快速模式先查文件名；全命中时不打开 JPEG，也不读取源图/预览时间戳。
        cache_paths = _PersistentThumbPaths.resolve(source_path, task.current_dir, task.current_dir)
        if not cache_paths.scope and not task.refresh_id:
            return source_path, 0, 1, 0
        load_target_path = ""
        source_stamp = None
        inputs = None
        if not task.fast_cache_check and not task.refresh_id:
            load_target_path = _resolve_thumb_source_path(
                source_path, task.report_cache, task.report_root_dir or task.current_dir,
            )
            inputs = _thumb_input_versions(source_path, load_target_path)
            source_stamp = max((v[0] for v in inputs.values()), default=0.0)
        missing_sizes = [
            size
            for size in task.sizes
            if task.refresh_id or not _existing_persistent_thumb_cache_path_for_exact_size(
                source_path,
                task.current_dir,
                size,
                source_stamp=source_stamp,
                selected_dir=task.current_dir,
                existence_only=task.fast_cache_check,
                cache_paths=cache_paths,
            )
        ]
        if not missing_sizes:
            return source_path, 0, 1, 0
        if stop_event.is_set():
            return source_path, 0, 0, 1
        if task.refresh_id:
            # 同时刷新已存在的大尺寸层级，避免以后切换尺寸又显示旧图。
            missing_sizes = sorted(set(missing_sizes) | {
                size for size in _THUMB_SIZE_STEPS
                if _existing_persistent_thumb_cache_path_for_exact_size(
                    source_path, task.current_dir, size, selected_dir=task.current_dir,
                    existence_only=True, cache_paths=cache_paths,
                )
            })
            load_target_path = task.refresh_source_path or source_path
        elif not load_target_path:
            load_target_path = _resolve_thumb_source_path(
                source_path, task.report_cache, task.report_root_dir or task.current_dir,
            )
        if inputs is None:
            inputs = _thumb_input_versions(source_path, load_target_path)
            source_stamp = max((v[0] for v in inputs.values()), default=0.0)
        if load_target_path not in inputs:
            return source_path, 0, 0, 1
        input_mtime = inputs[load_target_path][0]
        if task.refresh_id:
            from app_common.video import video_thumbnail_rgb
            result = (video_thumbnail_rgb(load_target_path, max(missing_sizes), cancelled=stop_event.is_set)
                      if is_video(load_target_path)
                      else thumb_stream.load_thumbnail_rgb(load_target_path, max(missing_sizes)))
            base_image = _rgb_bytes_to_qimage(*result) if result is not None else None
        else:
            # 可复用视口留下的临时图。这里直接生成正式各档，无需再编码一份同尺寸哈希 JPEG。
            base_image = _load_thumbnail_image(load_target_path, max(missing_sizes), task.current_dir,
                                               cancelled=stop_event.is_set, write_cache=False, mtime=input_mtime)
        if stop_event.is_set():
            return source_path, 0, 0, 1
        if base_image is None or base_image.isNull():
            return source_path, 0, 0, 1
        # 源图或报告预览可能在解码时被替换。不能给旧像素盖上新时间戳，也不能覆盖旧缓存。
        if _thumb_input_versions(source_path, load_target_path) != inputs:
            return source_path, 0, 0, 1
        # 解码期间用户可能清除了缓存目录，不擅自重新创建 .superpicky。
        if cache_paths.scope and not os.path.isdir(cache_paths.scope):
            return source_path, 0, 0, 1
        wrote_any = False
        failed = False
        for size in missing_sizes:
            if stop_event.is_set():
                break
            target_path = cache_paths.target(size)
            if not target_path and task.refresh_id:
                target_path = _thumb_disk_cache_path(load_target_path, input_mtime, size, task.current_dir)
            output_image = base_image if size >= max(missing_sizes) else _scale_qimage_for_thumb(base_image, size)
            if (
                target_path
                and not output_image.isNull()
                and _thumb_image_matches_size_for_source(source_path, output_image.width(), output_image.height(), size)
                and _write_persistent_thumb_cache_image(target_path, output_image, source_stamp=source_stamp)
            ):
                wrote_any = True
            else:
                failed = True
        return source_path, int(wrote_any), 0, int(failed or not wrote_any)

    def _process_serialized_task(self, task, stop_event):
        # 仅正在生成或等待同一照片的任务需要锁。持有局部强引用直到完成，
        # 避免长期驻留的协调器为浏览过的每张照片永久保留一把锁。
        with self._queue_lock:
            lock = self._source_locks.get(task.key[0])
            if lock is None:
                lock = self._source_locks[task.key[0]] = threading.Lock()
        with lock:
            return self._process_task(task, stop_event)

    def _refresh_is_obsolete(self, task):
        return bool(task.refresh_id and self._latest_refresh.get(task.key[0]) != task.refresh_id)

    def _complete_task(
        self,
        task: PersistentThumbCacheTask,
        generated: int,
        skipped: int,
        failed: int,
        current_path: str,
    ) -> tuple[int, int, int, int, int, str]:
        with self._queue_lock:
            if self._inflight.get(task.key) is not task:
                return self._focus_snapshot_locked()
            self._inflight.pop(task.key)
            if task.refresh_id and not self._stop_event.is_set() and not self._refresh_is_obsolete(task):
                self._latest_refresh.pop(task.key[0], None)
                self.thumbnail_refreshed.emit(task.source_path, bool(generated))
            self._completed_results[task.key] = (int(generated), int(skipped), int(failed))
            if task.key in self._focus_keys and task.key not in self._focus_done_keys:
                self._focus_done_keys.add(task.key)
                self._focus_generated += int(generated)
                self._focus_skipped += int(skipped)
                self._focus_failed += int(failed)
                self._focus_current_path = os.path.normpath(current_path) if current_path else ""
            return self._focus_snapshot_locked()

    def _run_shared(self):
        pending = {}
        last_emit_at = 0.0
        producer = None
        def cancelled(task):
            with self._queue_lock:
                return (self._stop_event.is_set() or self._refresh_is_obsolete(task)
                        or self._inflight.get(task.key) is not task)
        try:
            while not self._stop_event.is_set() and not self.isInterruptionRequested():
                self._wake_event.clear()
                with self._queue_lock:
                    unfinished = not self._task_queue.empty() or bool(pending)
                if unfinished and producer is None:
                    producer = self._work_pool.begin_producer(WorkKind.THUMBNAIL)
                for future, task in list(pending.items()):
                    if cancelled(task) and not future.running():
                        self._work_pool.cancel(future)
                    if not future.done():
                        continue
                    pending.pop(future)
                    if future.cancelled() or cancelled(task):
                        with self._queue_lock:
                            if self._inflight.get(task.key) is task:
                                self._inflight.pop(task.key)
                        continue
                    try:
                        path, generated, skipped, failed = future.result()
                    except Exception:
                        _log.exception('[persistent.pool] decode failed path=%r', task.source_path)
                        path, generated, skipped, failed = task.source_path, 0, 0, 1
                    snapshot = self._complete_task(task, generated, skipped, failed, path)
                    now = _time.perf_counter()
                    if snapshot[0] == 1 or snapshot[0] >= snapshot[1] or now - last_emit_at >= 0.15:
                        self.progress_updated.emit(*snapshot)
                        last_emit_at = now
                while len(pending) < self._worker_count and not self._stop_event.is_set():
                    with self._queue_lock:
                        task = self._pop_next_task_locked()
                    if task is None:
                        break
                    if cancelled(task):
                        with self._queue_lock:
                            if self._inflight.get(task.key) is task:
                                self._inflight.pop(task.key)
                        continue
                    future = self._work_pool.submit_action(
                        PersistentThumbnailAction(self._process_serialized_task, task,
                                                  cancelled=lambda t=task: cancelled(t)),
                        kind=WorkKind.THUMBNAIL, priority=PREFETCH if task.refresh_id else PERSISTENT)
                    pending[future] = task
                    _wake_on_completion(future, self._wake_event)
                if not pending:
                    self._work_pool.end_producer(WorkKind.THUMBNAIL, producer)
                    producer = None
                if not self._stop_event.is_set() and not self.isInterruptionRequested():
                    self._wake_event.wait()
        except BrowserPoolClosed:
            pass  # 关闭与最后一次提交交错时，仍等已运行的任务退出。
        finally:
            self._stop_event.set()
            for future in pending:
                self._work_pool.cancel(future)
            _futures.wait(pending)
            with self._queue_lock:
                snapshot = self._focus_snapshot_locked()
            self._work_pool.end_producer(WorkKind.THUMBNAIL, producer)
            self.finished_summary.emit(*snapshot[:5])

    def run(self) -> None:
        if self._work_pool is not None:
            self._run_shared()
            return
        started_at = _time.perf_counter()
        last_emit_at = 0.0

        def emit_progress(snapshot: tuple[int, int, int, int, int, str], force: bool = False) -> None:
            nonlocal last_emit_at
            now = _time.perf_counter()
            done, total, generated, skipped, failed, current_path = snapshot
            if (
                not force
                and done < total
                and done != 1
                and done % 8 != 0
                and (now - last_emit_at) < 0.15
            ):
                return
            last_emit_at = now
            self.progress_updated.emit(
                done,
                total,
                generated,
                skipped,
                failed,
                current_path,
            )

        _log.info(
            "[PersistentThumbCacheWorker.run] START queued=%s workers=%s",
            int(self._task_queue.qsize()),
            self._worker_count,
        )
        executor: _futures.ThreadPoolExecutor | None = None
        try:
            executor = _futures.ThreadPoolExecutor(
                max_workers=self._worker_count,
                thread_name_prefix="thumb_preview",
            )
            while not self.isInterruptionRequested() and not self._stop_event.is_set():
                batch: list[PersistentThumbCacheTask] = []
                with self._queue_lock:
                    while len(batch) < self._worker_count:
                        task = self._pop_next_task_locked()
                        if task is None:
                            break
                        batch.append(task)
                if not batch:
                    self._wake_event.wait(0.10)
                    self._wake_event.clear()
                    continue
                futures = {
                    executor.submit(self._process_serialized_task, task, self._stop_event): task
                    for task in batch
                }
                for future in _futures.as_completed(futures):
                    task = futures[future]
                    try:
                        current_path, generated_inc, skipped_inc, failed_inc = future.result()
                    except Exception:
                        current_path = task.source_path
                        generated_inc = 0
                        skipped_inc = 0
                        failed_inc = 1
                    snapshot = self._complete_task(
                        task,
                        generated_inc,
                        skipped_inc,
                        failed_inc,
                        current_path,
                    )
                    emit_progress(snapshot)
                    if self.isInterruptionRequested() or self._stop_event.is_set():
                        break
        finally:
            self._stop_event.set()
            if executor is not None:
                try:
                    executor.shutdown(wait=True, cancel_futures=True)
                except Exception:
                    pass
            with self._queue_lock:
                snapshot = self._focus_snapshot_locked()
            emit_progress(snapshot, force=True)
            done, total, generated, skipped, failed, _current_path = snapshot
            self.finished_summary.emit(done, total, generated, skipped, failed)
            _log.info(
                "[PersistentThumbCacheWorker.run] END focus_processed=%s/%s generated=%s skipped=%s failed=%s elapsed=%.2fs",
                done,
                total,
                generated,
                skipped,
                failed,
                _time.perf_counter() - started_at,
            )


__all__ = [name for name in globals() if not name.startswith('__')]
