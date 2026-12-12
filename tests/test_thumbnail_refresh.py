"""快速缓存存在检查与显式刷新：真实缓存、失败保留及线程交错。"""
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import time

from PIL import Image
import pytest
from PyQt6.QtGui import QColor, QImage

from app_common.file_browser import _browser_core as core, _thumbnail as thumbs


def picture(path, color="blue", size=(640, 480)):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return str(path)


def task_for(tmp_path, *, refresh=False, scoped=True):
    if scoped:
        (tmp_path / ".superpicky").mkdir(exist_ok=True)
    source = picture(tmp_path / "中文 照片.jpg")
    return thumbs.PersistentThumbCacheTask(source, str(tmp_path), {}, str(tmp_path), (128,),
                                            fast_cache_check=True, refresh_id=int(refresh))


def cache_for(task, size=128, color="red"):
    target = core._persistent_thumb_cache_path_for_file(
        task.source_path, task.current_dir, size, selected_dir=task.current_dir)
    picture(target, color, (size, size * 3 // 4))
    return Path(target)


def forbidden(*args, **kwargs):
    raise AssertionError("快速缓存命中不应读取内容、来源时间戳或解码")


def test_fast_check_accepts_existing_filename_without_opening_image(tmp_path, monkeypatch):
    task = task_for(tmp_path)
    cached = cache_for(task)
    cached.write_bytes(b"not a jpeg")
    os.utime(cached, (1, 1))
    monkeypatch.setattr(core, "_thumb_cache_image_dimensions", forbidden)
    monkeypatch.setattr(thumbs, "_resolve_thumb_source_path", forbidden)
    monkeypatch.setattr(thumbs, "_thumb_source_stamp", forbidden)
    monkeypatch.setattr(thumbs, "_thumb_input_versions", forbidden)
    monkeypatch.setattr(thumbs, "_load_thumbnail_image", forbidden)
    assert thumbs.PersistentThumbCacheWorker._process_task(task, threading.Event()) == (task.source_path, 0, 1, 0)
    cached.unlink()
    assert not core._existing_persistent_thumb_cache_path_for_exact_size(
        task.source_path, task.current_dir, 128, selected_dir=task.current_dir, existence_only=True)


def test_refresh_uses_original_and_replaces_existing_tiers_only(tmp_path, monkeypatch):
    task = task_for(tmp_path, refresh=True)
    cached = [cache_for(task), cache_for(task, 512)]
    preview = Path(core._preview_cache_target_for_file(task.source_path, task.current_dir))
    picture(preview, "green")
    preview_before = preview.read_bytes()
    source_before = Path(task.source_path).read_bytes()
    other = picture(tmp_path / ".superpicky/thumb_cache/128/other.jpg", "yellow")
    other_before = Path(other).read_bytes()
    monkeypatch.setattr(thumbs, "_load_thumbnail_image", forbidden)
    assert thumbs.PersistentThumbCacheWorker._process_task(task, threading.Event()) == (task.source_path, 1, 0, 0)
    for path in cached:
        with Image.open(path) as image:
            red, green, blue = image.getpixel((0, 0))
            assert blue > 200 and red < 20 and green < 20
    assert not (tmp_path / ".superpicky/thumb_cache/2048").exists()
    assert Path(task.source_path).read_bytes() == source_before
    assert preview.read_bytes() == preview_before
    assert Path(other).read_bytes() == other_before


def test_refresh_failure_and_cancellation_keep_old_cache(tmp_path, monkeypatch):
    task = task_for(tmp_path, refresh=True)
    cache = cache_for(task)
    before = cache.read_bytes()
    monkeypatch.setattr(thumbs.thumb_stream, "load_thumbnail_rgb", lambda *_: None)
    assert thumbs.PersistentThumbCacheWorker._process_task(task, threading.Event())[3] == 1
    assert cache.read_bytes() == before
    cancelled = threading.Event()
    cancelled.set()
    monkeypatch.setattr(thumbs.thumb_stream, "load_thumbnail_rgb", forbidden)
    assert thumbs.PersistentThumbCacheWorker._process_task(task, cancelled)[3] == 1
    assert cache.read_bytes() == before


def test_refresh_without_scope_uses_local_cache(tmp_path, monkeypatch):
    # A developer's home may contain .superpicky above pytest's temporary root.
    monkeypatch.setattr(core, "_find_cache_superpicky_dir_for_file", lambda *_a, **_k: "")
    monkeypatch.setattr(core, "_thumb_disk_cache_dir", lambda: str(tmp_path / "local"))
    task = task_for(tmp_path, refresh=True, scoped=False)
    assert thumbs.PersistentThumbCacheWorker._process_task(task, threading.Event())[1:] == (1, 0, 0)
    cached = core._thumb_disk_cache_path(task.source_path, os.path.getmtime(task.source_path), 128, task.current_dir)
    assert Path(cached).is_file()
    assert not (tmp_path / ".superpicky").exists()


def test_persistent_image_is_loaded_directly_without_duplicate_disk_cache(tmp_path, monkeypatch):
    task = task_for(tmp_path)
    cache_for(task)
    memory = thumbs.ThumbnailMemoryCache()
    loader = thumbs.ThumbnailLoader(128, 1, current_dir=task.current_dir, thumb_cache=memory, fast_cache_check=True)
    loader.set_desired_paths([task.source_path], [])
    monkeypatch.setattr(thumbs, "_read_thumb_from_disk_cache", forbidden)
    monkeypatch.setattr(thumbs, "_schedule_thumb_disk_cache_write", forbidden)
    frames = []
    loader._load_single(task.source_path, lambda *args: frames.append(args), allow_progressive=True)
    assert len(frames) == 1
    assert frames[0][2].pixelColor(0, 0).red() > 200
    assert memory.get(task.source_path, 128) is not None


def test_automatic_decode_does_not_recreate_removed_scope(tmp_path, monkeypatch):
    task = task_for(tmp_path)
    scope = tmp_path / ".superpicky"

    def remove_scope(*args, **kwargs):
        scope.rmdir()
        return QImage(128, 96, QImage.Format.Format_RGB32)

    monkeypatch.setattr(thumbs, "_load_thumbnail_image", remove_scope)
    assert thumbs.PersistentThumbCacheWorker._process_task(task, threading.Event())[3] == 1
    assert not scope.exists()


@pytest.mark.parametrize("refresh,fast", [(False, True), (False, False), (True, True)])
def test_replacement_during_decode_cannot_publish_old_pixels(tmp_path, monkeypatch, refresh, fast):
    task = replace(task_for(tmp_path, refresh=refresh), fast_cache_check=fast)
    target = Path(core._persistent_thumb_cache_path_for_file(
        task.source_path, task.current_dir, 128, selected_dir=task.current_dir))
    before = cache_for(task).read_bytes() if refresh else None
    original_decode = thumbs.thumb_stream.load_thumbnail_rgb

    def decode_then_replace(path, size):
        result = original_decode(path, size)
        # 模拟同步工具以原时间戳原子替换照片。旧图仍能正常解码，但不能发布成新图的缓存。
        original = os.stat(path)
        replacement = picture(tmp_path / "替换.jpg", "green", (1280, 960))
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, path)
        return result

    monkeypatch.setattr(thumbs.thumb_stream, "load_thumbnail_rgb", decode_then_replace)
    process = thumbs.PersistentThumbCacheWorker._process_task
    assert process(task, threading.Event())[1:] == (0, 0, 1)
    assert (target.read_bytes() if target.exists() else None) == before
    monkeypatch.setattr(thumbs.thumb_stream, "load_thumbnail_rgb", original_decode)
    assert process(task, threading.Event())[1:] == (1, 0, 0)
    with Image.open(target) as image:
        assert image.getpixel((0, 0))[1] > 110


@pytest.mark.parametrize("extension", [".jpg", ".HIF"])
def test_memory_hit_skips_target_lookup_and_shares_owned_pixels(tmp_path, monkeypatch, extension):
    path = str(tmp_path / ("缓存照片" + extension))
    memory = thumbs.ThumbnailMemoryCache()
    source = QImage(128, 96, QImage.Format.Format_RGB32)
    source.fill(QColor("red"))
    memory.put(path, 128, source)
    cached = memory.get(path, 128)
    loader = thumbs.ThumbnailLoader(128, 3, current_dir=str(tmp_path), thumb_cache=memory)
    loader.set_desired_paths([path])
    monkeypatch.setattr(loader, "_resolve_load_target_path", forbidden)
    frames = []
    loader._load_single(path, lambda token, path, image: frames.append(image), allow_progressive=True)
    assert len(frames) == 1 and frames[0].cacheKey() == cached.cacheKey()
    frames[0].fill(QColor("green"))
    assert memory.get(path, 128).pixelColor(0, 0) == QColor("red")


@pytest.mark.parametrize("fast", [True, False])
def test_smaller_persistent_file_cannot_fill_larger_tier(tmp_path, fast):
    task = task_for(tmp_path)
    cache_for(task, 128, "red")
    memory = thumbs.ThumbnailMemoryCache()
    loader = thumbs.ThumbnailLoader(512, 3, current_dir=str(tmp_path), thumb_cache=memory, fast_cache_check=fast)
    loader.set_desired_paths([task.source_path])
    try:
        loader._load_single(task.source_path, lambda *_: None, allow_progressive=False)
        cached = memory.get(task.source_path, 512)
        assert cached.width() == 512 and cached.pixelColor(0, 0).blue() > 200
    finally:
        core._shutdown_thumb_disk_writer()


def test_persistent_generation_decodes_once_and_writes_only_requested_tiers(tmp_path, monkeypatch):
    task = replace(task_for(tmp_path), sizes=(128, 256, 512))
    decoded = []
    read = core.thumb_stream.load_thumbnail_rgb

    def decode(path, size):
        decoded.append((path, size))
        return read(path, size)

    monkeypatch.setattr(core.thumb_stream, "load_thumbnail_rgb", decode)
    monkeypatch.setattr(core, "_schedule_thumb_disk_cache_write", forbidden)
    process = thumbs.PersistentThumbCacheWorker._process_task
    assert process(task, threading.Event())[1:] == (1, 0, 0)
    assert decoded == [(task.source_path, 512)]
    files = list((tmp_path / ".superpicky").rglob("*.jpg"))
    assert len(files) == 3
    for path in files:
        assert path.name.endswith(".thumb.jpg")
        with Image.open(path) as image:
            assert image.width == int(path.parent.name)
    probes = []
    lookup = core._find_cache_superpicky_dir_for_file

    def counted(*args):
        probes.append(args)
        return lookup(*args)

    monkeypatch.setattr(core, "_find_cache_superpicky_dir_for_file", counted)
    assert process(task, threading.Event())[1:] == (0, 1, 0)
    assert len(probes) == len(decoded) == 1


@pytest.mark.parametrize("limit", ["bytes", "items"])
def test_slow_transient_writer_is_bounded_deduplicated_and_drained(tmp_path, monkeypatch, limit):
    core._shutdown_thumb_disk_writer()
    source = QImage(128, 96, QImage.Format.Format_RGB32)
    source.fill(QColor("red"))
    size = source.sizeInBytes()
    targets = [str(tmp_path / f"缓存-{i}.jpg") for i in range(3)]
    entered, release = threading.Event(), threading.Event()
    writes = []
    save = core._write_persistent_thumb_cache_image

    def blocked(target, image):
        writes.append(target)
        entered.set()
        assert release.wait(3)
        return save(target, image)

    monkeypatch.setattr(core, "_write_persistent_thumb_cache_image", blocked)
    if limit == "bytes":
        monkeypatch.setattr(core, "_THUMB_DISK_WRITE_MAX_BYTES", 2 * size)
    else:
        monkeypatch.setattr(core, "_THUMB_DISK_WRITE_MAX_ITEMS", 2)
    try:
        core._schedule_thumb_disk_cache_write(targets[0], source)
        assert entered.wait(3)
        for target in targets:
            core._schedule_thumb_disk_cache_write(target, source)
        source.fill(QColor("green"))
        assert core._THUMB_DISK_WRITE_BYTES == 2 * size
        assert len(core._THUMB_DISK_WRITES) == 2
        assert not any(tmp_path.iterdir())
    finally:
        release.set()
        core._shutdown_thumb_disk_writer()
    assert core._THUMB_DISK_WRITE_BYTES == 0 and not core._THUMB_DISK_WRITES
    assert writes == targets[:2]
    for target in writes:
        assert QImage(target).pixelColor(0, 0).red() > 200
    assert not list(tmp_path.glob("*.tmp-*"))


def test_scope_and_report_discovery_are_per_directory_per_call(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app_common.file_browser import _panel

    files = [str(tmp_path / directory / f"白鹭-{i}.jpg") for i in range(50) for directory in ("甲", "乙")]
    panel = SimpleNamespace(_current_dir=str(tmp_path))
    calls = {"panel": [], "scope": [], "report": []}

    def lookup(kind):
        def find(path, selected):
            directory = Path(path).parent
            calls[kind].append(directory)
            return str(directory / ".superpicky") if kind != "report" else ""
        return find

    monkeypatch.setattr(_panel, "_find_cache_superpicky_dir_for_file", lookup("panel"))
    monkeypatch.setattr(thumbs, "_find_cache_superpicky_dir_for_file", lookup("scope"))
    monkeypatch.setattr(thumbs, "_report_root_dir_for_file", lookup("report"))
    for n in (1, 2):
        scoped, missing, roots = _panel.FileListPanel._filter_paths_with_cache_scope(panel, files)
        assert scoped == files and not missing and len(roots) == 2
        tasks = thumbs.PersistentThumbCacheWorker._build_tasks(files, str(tmp_path), report_cache={}, sizes=[128])
        assert len(tasks) == 100
        assert all(len(paths) == n * 2 for paths in calls.values())


def test_memory_invalidation_rejects_late_results_and_preserves_other_photos():
    memory = thumbs.ThumbnailMemoryCache()
    image = QImage(64, 48, QImage.Format.Format_RGB32)
    image.fill(QColor("red"))
    memory.put("中文.jpg", 64, image)
    memory.put("other.png", 128, image)
    old_generation = memory.generation("中文.jpg")
    memory.invalidate(["中文.jpg"])
    memory.put("中文.jpg", 64, image, generation=old_generation)
    assert memory.get("中文.jpg", 64) is None
    assert memory.get("other.png", 128) is not None
    assert memory.stats()["bytes"] == image.sizeInBytes()


def test_fast_preview_miss_only_promotes_visible_frame():
    from types import SimpleNamespace
    from app_common.file_browser._panel import FileListPanel

    promoted = []
    panel = SimpleNamespace(
        _background_shutdown_requested=False, use_unified_worker_pool=True, _thumb_size=256,
        _thumbnail_loader=SimpleNamespace(_size=256, isRunning=lambda: True, promote=promoted.extend),
        _persistent_thumb_cache_worker=SimpleNamespace(isRunning=lambda: True, enqueue_paths=forbidden),
        _persistent_thumb_cache_pending_paths=["白鹭.jpg", "飞鸟.jpg"],
    )
    FileListPanel._prioritize_fast_preview_thumbnail(panel, "飞鸟.jpg")
    assert promoted == ["飞鸟.jpg"]
    assert panel._persistent_thumb_cache_pending_paths == ["白鹭.jpg", "飞鸟.jpg"]


def test_shared_worker_revisiting_same_path_rejects_previous_future(tmp_path, monkeypatch):
    from app_common.file_browser._work_pool import BrowserWorkPool

    task = task_for(tmp_path)
    other = picture(tmp_path / "另一张.jpg")
    pool = BrowserWorkPool(3, 2)
    worker = thumbs.PersistentThumbCacheWorker([task.source_path], task.current_dir, sizes=[128], work_pool=pool)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    complete = worker._complete_task

    def process(job, stop):
        calls.append((job.source_path, stop))
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
            return job.source_path, 0, 0, 1
        return job.source_path, 1, 0, 0

    def record(*args):
        snapshot = complete(*args)
        finished.set()
        return snapshot

    monkeypatch.setattr(worker, "_process_task", process)
    monkeypatch.setattr(worker, "_complete_task", record)
    worker.start()
    try:
        assert entered.wait(3)
        worker.enqueue_paths([other], task.current_dir, sizes=[128], replace_focus=True)
        worker.enqueue_paths([task.source_path], task.current_dir, sizes=[128], replace_focus=True)
        assert calls[0][1].is_set()
        release.set()
        assert finished.wait(3)
        assert [path for path, _ in calls] == [task.source_path, task.source_path]
        assert worker.focus_snapshot() == (1, 1, 1, 0, 0, task.source_path)
        with pool._condition:
            assert pool._condition.wait_for(lambda: not pool.snapshot()["thumbnail_demand"], 3)
    finally:
        release.set()
        worker.stop()
        assert worker.wait(3000)
        assert pool.shutdown(timeout=3)


def test_latest_viewport_replaces_unstarted_prefetch(monkeypatch):
    from app_common.file_browser._work_pool import BrowserWorkPool, VISIBLE

    pool = BrowserWorkPool(3, 2)
    loader = thumbs.ThumbnailLoader(128, 1, work_pool=pool)
    entered, release, queued, replaced = (threading.Event() for _ in range(4))
    calls = []
    submit = pool.submit_action

    def observe(action, **options):
        future = submit(action, **options)
        if action.path == "旧二.jpg":
            queued.set()
        if action.path == "可见.jpg":
            replaced.set()
        return future

    def decode(path, emit, *, allow_progressive):
        calls.append(path)

    pool.submit(lambda: (entered.set(), release.wait(5)), priority=VISIBLE)
    monkeypatch.setattr(pool, "submit_action", observe)
    monkeypatch.setattr(loader, "_load_single", decode)
    try:
        assert entered.wait(2)
        loader.replace_pending([], ["旧一.jpg", "旧二.jpg"])
        loader.start()
        assert queued.wait(2)
        loader.replace_pending(["可见.jpg"], ["下一张.jpg"])
        assert replaced.wait(2)
        release.set()
        assert loader.wait(3000)
        assert calls == ["可见.jpg", "下一张.jpg"]
    finally:
        release.set()
        loader.stop()
        assert loader.wait(3000)
        assert pool.shutdown(timeout=3)


def test_shared_viewport_can_request_evicted_frame_while_slow_peer_runs(monkeypatch):
    from app_common.file_browser._work_pool import BrowserWorkPool

    pool = BrowserWorkPool(4, 2)
    loader = thumbs.ThumbnailLoader(128, 1, work_pool=pool)
    release, first_done, second_done = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def decode(path, emit, *, allow_progressive):
        if path == "慢图.jpg":
            release.wait(4)
        elif path == "白鹭.jpg":
            seen.append(path)
            if len(seen) == 2:
                second_done.set()
        elif path == "下一页.jpg":
            first_done.set()

    monkeypatch.setattr(loader, "_load_single", decode)
    # 两个在途任务填满窗口。第三个任务开始时，第一张快图的 Future 已结算。
    loader._max_workers = 2
    loader.replace_pending(["慢图.jpg", "白鹭.jpg", "下一页.jpg"])
    loader.start()
    try:
        assert first_done.wait(2)
        loader.replace_pending(["白鹭.jpg"])
        assert second_done.wait(2) and len(seen) == 2
    finally:
        release.set()
        loader.stop()
        assert loader.wait(3000)
        assert pool.shutdown(timeout=3)


def test_idle_cache_worker_wakes_for_qt_interruption(tmp_path, monkeypatch):
    from app_common.file_browser._work_pool import BrowserWorkPool

    pool = BrowserWorkPool(3, 2)
    worker = thumbs.PersistentThumbCacheWorker([], str(tmp_path), work_pool=pool)
    sleeping = threading.Event()
    wait = worker._wake_event.wait

    def observe_wait(*args):
        sleeping.set()
        return wait(*args)

    monkeypatch.setattr(worker._wake_event, "wait", observe_wait)
    worker.start()
    try:
        assert sleeping.wait(2)
        worker.requestInterruption()
        assert worker.wait(2000)
    finally:
        worker.stop()
        assert worker.wait(3000)
        assert pool.shutdown(timeout=3)


def test_same_source_automatic_work_cannot_overwrite_manual_refresh(tmp_path, monkeypatch):
    task = task_for(tmp_path)
    worker = thumbs.PersistentThumbCacheWorker([task.source_path], task.current_dir, sizes=[128], fast_cache_check=True)
    old_entered, release_old = threading.Event(), threading.Event()
    calls = []
    process = worker._process_task

    def controlled(job, stop):
        calls.append(job.refresh_id)
        if not job.refresh_id:
            old_entered.set()
            assert release_old.wait(3)
        return process(job, stop)

    monkeypatch.setattr(worker, "_process_task", controlled)
    with ThreadPoolExecutor(2) as pool:
        old = pool.submit(worker._process_serialized_task, task, threading.Event())
        assert old_entered.wait(3)
        forced = pool.submit(worker._process_serialized_task, replace(task, refresh_id=1), threading.Event())
        assert calls == [0]
        release_old.set()
        assert old.result(timeout=3)[3] == 0
        assert forced.result(timeout=3)[3] == 0
    assert calls == [0, 1]
    core._shutdown_thumb_disk_writer()


@pytest.mark.parametrize("shutdown", [False, True])
def test_refresh_survives_scope_change_but_cancels_on_shutdown(tmp_path, monkeypatch, shutdown):
    from app_common.file_browser._work_pool import BrowserWorkPool
    task = task_for(tmp_path)
    cached = cache_for(task)
    before = cached.read_bytes()
    pool = BrowserWorkPool(3, 2)
    worker = thumbs.PersistentThumbCacheWorker([], task.current_dir, work_pool=pool, fast_cache_check=True)
    entered, release = threading.Event(), threading.Event()
    original = worker._process_task

    def blocked(job, stop):
        entered.set()
        assert release.wait(3)
        return original(job, stop)

    monkeypatch.setattr(worker, "_process_task", blocked)
    worker.enqueue_paths([task.source_path], task.current_dir, sizes=[128], force_refresh=True)
    worker.start()
    try:
        assert entered.wait(3)
        worker.enqueue_paths([], str(tmp_path / "another folder"), replace_focus=True)
        if shutdown:
            worker.stop()
        release.set()
        if shutdown:
            assert worker.wait(3000)
            assert cached.read_bytes() == before
        else:
            deadline = time.monotonic() + 3
            while not worker._completed_results:
                assert time.monotonic() < deadline
                threading.Event().wait(.005)
            assert next(iter(worker._completed_results.values())) == (1, 0, 0)
            with Image.open(cached) as result:
                assert result.getpixel((0, 0))[2] > 200
    finally:
        release.set()
        worker.stop()
        assert worker.wait(3000)
        assert pool.shutdown(timeout=3)
