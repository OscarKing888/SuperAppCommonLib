from __future__ import annotations

from concurrent.futures import wait
import threading
import time
import pytest

from app_common.file_browser._work_pool import BrowserWorkPool, VISIBLE, PREFETCH, PERSISTENT, METADATA
from app_common.exif_io import exiftool_runner as runner
from app_common.file_browser._work_action import MetadataReadAction, ThumbnailAction, PersistentThumbnailAction
from app_common.file_browser._work_policy import WorkKind


def test_constructor_failure_shuts_down_started_workers(monkeypatch):
    started = []
    real_start = threading.Thread.start

    def limited_start(worker):
        if len(started) == 2:
            raise RuntimeError("no threads")
        real_start(worker)
        started.append(worker)

    with monkeypatch.context() as scoped:
        scoped.setattr(threading.Thread, "start", limited_start)
        with pytest.raises(RuntimeError, match="no threads"):
            BrowserWorkPool(5, 2)
    assert len(started) == 2 and all(not thread.is_alive() for thread in started)


def test_cancel_with_busy_pool_removes_job_and_notifies_waiters():
    pool = BrowserWorkPool(3, 2)
    gate, started = threading.Event(), threading.Event()
    try:
        active = pool.submit(lambda: (started.set(), gate.wait(5)), priority=VISIBLE)
        assert started.wait(2)
        first = pool.submit(lambda: "new", priority=VISIBLE)
        stale = pool.submit(lambda: "stale", priority=PREFETCH)
        direct = pool.submit(lambda: "cancelled", priority=PERSISTENT)
        pool.cancel(stale)
        assert direct.cancel()
        pool.cancel_pending()
        assert pool.snapshot()["thumbnail_queued"] == 1
        assert not wait([stale, direct], timeout=1).not_done
        pool.cancel(active)
        assert active.running()
        gate.set()
        assert first.result(2) == "new"
    finally:
        gate.set()
        assert pool.shutdown(timeout=3)


def test_cancellation_callback_can_submit_replacement_without_dropping_it():
    pool = BrowserWorkPool(3, 2)
    started, release, stale = threading.Event(), threading.Event(), threading.Event()
    replacements = []
    try:
        pool.submit(lambda: (started.set(), release.wait(4)), priority=VISIBLE)
        assert started.wait(2)
        old = pool.submit(lambda: "旧图", priority=PREFETCH, cancelled=stale.is_set)

        def replace(_):
            pool.cancel_pending()
            replacements.append(pool.submit(lambda: "新图", priority=VISIBLE))

        old.add_done_callback(replace)
        stale.set()
        pool.cancel_pending()
        assert old.cancelled() and len(replacements) == 1
        assert not wait([old], timeout=1).not_done
        release.set()
        assert replacements[0].result(2) == "新图"
    finally:
        release.set()
        assert pool.shutdown(timeout=3)


def test_worker_cancelling_heap_head_can_reenter_cancel_pending(monkeypatch):
    pool = BrowserWorkPool(3, 2)
    stale = threading.Event()
    failures = []
    monkeypatch.setattr(threading, "excepthook", lambda args: failures.append(args.exc_value))
    try:
        # 让 worker 从两个过期任务开头的同一堆取下一项，第一项的回调会清理第二项。
        with pool._condition:
            first = pool.submit(lambda: 1, cancelled=stale.is_set)
            second = pool.submit(lambda: 2, cancelled=stale.is_set)
            first.add_done_callback(lambda _: pool.cancel_pending())
            current = pool.submit(lambda: 3)
            stale.set()
        assert current.result(2) == 3
        assert first.cancelled() and second.cancelled()
        assert not wait([first, second], timeout=1).not_done
    finally:
        assert pool.shutdown(timeout=3)
    assert not failures


def test_idle_pool_does_not_retain_completed_action_or_result():
    import weakref

    class Payload:
        pass

    pool = BrowserWorkPool(3, 2)
    try:
        released_action, released_result = threading.Event(), threading.Event()
        action = MetadataReadAction(lambda paths: Payload(), ["a.jpg"])
        weakref.finalize(action, released_action.set)
        future = pool.submit_action(action, kind=WorkKind.METADATA)
        value = future.result(2)
        weakref.finalize(value, released_result.set)
        del action, value, future
        assert released_action.wait(2) and released_result.wait(2)
    finally:
        assert pool.shutdown(timeout=3)


def test_thumbnail_priority_and_two_reserved_metadata_workers():
    pool = BrowserWorkPool(3, 2)
    blocked = threading.Event()
    started = threading.Barrier(2)
    meta_started = threading.Barrier(3)
    meta_release = threading.Event()
    seen = []
    def slow_thumb():
        started.wait(timeout=2)
        blocked.wait(3)
    def metadata():
        meta_started.wait(timeout=2)
        meta_release.wait(3)
        return 'metadata'
    try:
        old = [pool.submit(slow_thumb, priority=PERSISTENT) for _ in range(1)]
        started.wait(timeout=2)
        low = [pool.submit(lambda: seen.append('background'), priority=PERSISTENT) for _ in range(3)]
        prefetch = pool.submit(lambda: seen.append('prefetch'), priority=PREFETCH)
        visible = pool.submit(lambda: seen.append('visible'), priority=VISIBLE)
        meta = [pool.submit(metadata, priority=METADATA) for _ in range(2)]
        # Both metadata workers progress while every thumbnail worker is blocked.
        meta_started.wait(timeout=2)
        assert pool.snapshot()['thumbnail_active'] == 1
        blocked.set()
        wait(old + low + [visible, prefetch], timeout=3)
        assert seen[0] == 'visible'
        assert seen.index('prefetch') < seen.index('background')
        meta_release.set()
        assert [f.result(timeout=2) for f in meta] == ['metadata', 'metadata']
    finally:
        meta_release.set()
        blocked.set()
        assert pool.shutdown(timeout=3)


def test_metadata_does_not_take_viewport_capacity_before_thumbnail_timer():
    pool = BrowserWorkPool(4, 2)
    release = threading.Event()
    entered = threading.Barrier(3)
    def blocked():
        entered.wait(timeout=2)
        release.wait(3)
    try:
        pending = [pool.submit(blocked) for _ in range(2)]
        entered.wait(timeout=2)
        # Metadata was queued first; it must not capture all four pool threads.
        queued_meta = pool.submit(lambda: 'later metadata')
        frame = pool.submit(lambda: 'frame', priority=VISIBLE)
        assert frame.result(timeout=1) == 'frame'
        # The last thumbnail completed: capacity is now lent automatically.
        assert queued_meta.result(timeout=1) == 'later metadata'
    finally:
        release.set()
        assert pool.shutdown(timeout=3)


def test_list_mode_borrows_all_workers_and_cancel_purges_generation():
    pool = BrowserWorkPool(4, 2)
    pool.set_thumbnail_mode(False)
    release = threading.Event()
    started = threading.Barrier(5)
    cancelled = threading.Event()
    calls = []
    def blocked():
        started.wait(timeout=3)
        release.wait(3)
    try:
        active = [pool.submit(blocked) for _ in range(4)]
        started.wait(timeout=3)
        stale = [pool.submit(lambda: calls.append('stale'), cancelled=cancelled.is_set) for _ in range(6)]
        cancelled.set()
        pool.cancel_pending()
        assert all(f.cancelled() for f in stale)
        assert len(wait(stale, timeout=.1).done) == len(stale)
        new = pool.submit(lambda: 'new')
        release.set()
        assert new.result(timeout=2) == 'new'
        assert not calls
        assert len(pool._threads) == 4
    finally:
        release.set()
        assert pool.shutdown(timeout=3)


def test_exiftool_sessions_are_parallel_reused_and_closed(monkeypatch):
    instances = []
    barrier = threading.Barrier(2)
    class FakeExifTool:
        def __init__(self, path):
            self.path = path
            self.closed = False
            self.calls = 0
            instances.append(self)
        def execute(self, args, **kwargs):
            self.calls += 1
            assert kwargs['timeout'] == 20
            if args == ['first']:
                barrier.wait(timeout=2)
            return (threading.current_thread().name, id(self))
        def close(self):
            self.closed = True
    monkeypatch.setattr(runner, '_StayOpenExifTool', FakeExifTool)
    pool = BrowserWorkPool(4, 2)
    try:
        def read_twice():
            first = runner.run_exiftool('exiftool', ['first'])
            second = runner.run_exiftool('exiftool', ['second'])
            assert first == second
            return first
        futures = [pool.submit(read_twice) for _ in range(2)]
        values = [future.result(timeout=3) for future in futures]
        assert len({item[1] for item in values}) == 2
        assert len(instances) == 2
        assert all(item.calls == 2 for item in instances)
    finally:
        assert pool.shutdown(timeout=3)
    assert all(item.closed for item in instances)
    assert not runner._read_sessions


def test_binary_exiftool_read_cancel_kills_child_and_worker_reuses_slot():
    import subprocess
    import sys
    pool = BrowserWorkPool(3, 2)
    cancel = threading.Event()
    started = threading.Event()
    def binary_read():
        started.set()
        return runner.run_exiftool_once([sys.executable, '-c', 'import time; time.sleep(30)'],
                                       stdout=subprocess.PIPE)
    try:
        future = pool.submit(binary_read, priority=VISIBLE, cancelled=cancel.is_set)
        assert started.wait(2)
        cancel.set()
        try:
            future.result(timeout=2)
        except subprocess.CalledProcessError as exc:
            assert 'cancelled' in str(exc.stderr)
        else:
            raise AssertionError('child was not cancelled')
        assert pool.submit(lambda: 42, priority=VISIBLE).result(timeout=2) == 42
    finally:
        cancel.set()
        assert pool.shutdown(timeout=3)


def test_thumbnail_coordinator_refills_without_waiting_for_slow_peer(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from app_common.file_browser._thumbnail import ThumbnailLoader
    global _APP
    _APP = QApplication.instance() or QApplication([])
    pool = BrowserWorkPool(4, 2)
    loader = ThumbnailLoader(128, 1, work_pool=pool)
    release = threading.Event()
    slow_started = threading.Event()
    fast_finished = threading.Event()
    next_finished = threading.Event()
    def decode(path, emit, *, allow_progressive):
        if path == 'slow.jpg':
            slow_started.set()
            release.wait(3)
        elif path == 'fast.jpg':
            fast_finished.set()
        elif path == 'next.jpg':
            next_finished.set()
    monkeypatch.setattr(loader, '_load_single', decode)
    loader.enqueue(['slow.jpg', 'fast.jpg'])
    loader.start()
    try:
        assert slow_started.wait(2) and fast_finished.wait(2)
        loader.enqueue(['next.jpg'])
        assert next_finished.wait(1), 'next thumbnail waited for the slow batch peer'
        assert not release.is_set()
    finally:
        release.set()
        loader.stop()
        assert loader.wait(3000)
        assert pool.shutdown(timeout=3)


def test_metadata_small_batches_emit_before_slow_peer_and_cancel_remaining(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from app_common.file_browser._workers import MetadataLoader
    global _APP
    _APP = QApplication.instance() or QApplication([])
    pool = BrowserWorkPool(4, 2)
    loader = MetadataLoader([f'{i}.jpg' for i in range(40)], object(), work_pool=pool)
    release = threading.Event()
    batches = []
    sizes = []
    def read(chunk):
        sizes.append(len(chunk))
        if chunk[0] == '0.jpg':
            release.wait(3)
        return {path: {} for path in chunk}, {}, len(chunk)
    monkeypatch.setattr(loader, '_read_parse_chunk', read)
    loader.metadata_batch_ready.connect(lambda batch: batches.append(batch))
    loader.start()
    try:
        deadline = time.monotonic() + 2
        while not batches and time.monotonic() < deadline:
            _APP.processEvents()
            time.sleep(.005)
        assert batches and '0.jpg' not in batches[0]
        assert max(sizes) <= 8
        loader.stop()
        release.set()
        assert loader.wait(3000)
    finally:
        release.set()
        loader.stop()
        assert loader.wait(3000)
        assert pool.shutdown(timeout=3)


def test_coordinators_tolerate_shutdown_racing_with_submit(tmp_path):
    from app_common.file_browser._thumbnail import ThumbnailLoader, PersistentThumbCacheWorker
    from app_common.file_browser._workers import MetadataLoader
    pool = BrowserWorkPool(3, 2)
    pool.shutdown()
    (tmp_path / '.superpicky').mkdir()
    path = str(tmp_path / 'photo.jpg')
    thumbnail = ThumbnailLoader(128, 1, work_pool=pool)
    thumbnail.enqueue([path])
    metadata = MetadataLoader([path], object(), work_pool=pool)
    persistent = PersistentThumbCacheWorker([path], str(tmp_path), work_pool=pool)
    # A late submit must not escape QThread.run and abort the Qt application.
    for coordinator in (thumbnail, metadata, persistent):
        coordinator.run()


def test_real_worker_sessions_read_chinese_sidecar_without_modifying_original(tmp_path):
    from PIL import Image
    from app_common.exif_io import writer
    executable = writer.get_exiftool_executable_path()
    if not executable:
        pytest.skip('ExifTool is unavailable')
    photo = tmp_path / '中文照片.jpg'
    Image.new('RGB', (10, 8), 'blue').save(photo)
    original = photo.read_bytes()
    pool = BrowserWorkPool(3, 2)
    barrier = threading.Barrier(2)
    try:
        writer.run_exiftool_assignments(str(photo), ['-XMP-dc:Description=中文描述：翠鸟'])
        def read():
            barrier.wait(timeout=3)
            return writer.run_exiftool_json(str(photo.with_suffix('.xmp')))
        futures = [pool.submit(read) for _ in range(2)]
        for future in futures:
            records = future.result(timeout=5)
            assert any(value == '中文描述：翠鸟' for record in records for value in record.values())
        assert photo.read_bytes() == original
    finally:
        assert pool.shutdown(timeout=3)
        runner.close_exiftool_process()


def test_all_threads_execute_both_actions_and_capacity_rebalances_without_gui():
    pool = BrowserWorkPool(4, 2)
    condition = threading.Condition()
    entered = {'metadata': set(), 'thumbnail': set(), 'return': set(), 'initial': set()}
    release_meta = threading.Event()
    release_thumb = [threading.Event() for _ in range(4)]
    release_return = threading.Event()
    initial_thumb_release = threading.Event()

    def block(kind, release):
        with condition:
            entered[kind].add(threading.get_ident())
            condition.notify_all()
        assert release.wait(5)

    def await_count(kind, count):
        with condition:
            assert condition.wait_for(lambda: len(entered[kind]) == count, timeout=3)

    metadata_source = pool.begin_producer(WorkKind.METADATA)
    thumbnail_source = pool.begin_producer(WorkKind.THUMBNAIL)
    try:
        thumbnails = [pool.submit_action(
            PersistentThumbnailAction(lambda task, stop: block('initial', initial_thumb_release), i),
            kind=WorkKind.THUMBNAIL, priority=PERSISTENT) for i in range(2)]
        metadata = [pool.submit_action(
            MetadataReadAction(lambda paths: block('metadata', release_meta), [i]),
            kind=WorkKind.METADATA) for i in range(4)]
        await_count('metadata', 2)
        await_count('initial', 2)
        assert pool.snapshot()['thumbnail_active'] == 2
        # Finish thumbnail work, without a GUI progress callback or mode change.
        initial_thumb_release.set()
        for future in thumbnails:
            future.result(timeout=2)
        pool.end_producer(WorkKind.THUMBNAIL, thumbnail_source)
        await_count('metadata', 4)
        assert pool.snapshot()['metadata_active'] == 4

        # New thumbnails take the next freed slots; once metadata ends all four
        # workers, including the previous metadata reservation, execute thumbnails.
        thumbnail_source = pool.begin_producer(WorkKind.THUMBNAIL)
        thumbnails = [pool.submit_action(
            ThumbnailAction(lambda path, emit, **kw: block('thumbnail', release_thumb[path]),
                            i, None, allow_progressive=False),
            kind=WorkKind.THUMBNAIL, priority=VISIBLE) for i in range(4)]
        release_meta.set()
        for future in metadata:
            future.result(timeout=2)
        pool.end_producer(WorkKind.METADATA, metadata_source)
        await_count('thumbnail', 4)
        assert entered['metadata'] == entered['thumbnail']

        # Metadata arriving while all lanes are borrowed regains its minimum
        # two slots as running thumbnails finish, without replacing any thread.
        metadata_source = pool.begin_producer(WorkKind.METADATA)
        returned = [pool.submit_action(
            MetadataReadAction(lambda paths: block('return', release_return), [i]),
            kind=WorkKind.METADATA) for i in range(2)]
        release_thumb[0].set()
        release_thumb[1].set()
        await_count('return', 2)
        assert pool.snapshot()['metadata_active'] == 2
        assert pool.snapshot()['thumbnail_active'] == 2
        assert len(pool._threads) == 4
    finally:
        initial_thumb_release.set()
        release_meta.set()
        release_return.set()
        for event in release_thumb:
            event.set()
        pool.end_producer(WorkKind.METADATA, metadata_source)
        pool.end_producer(WorkKind.THUMBNAIL, thumbnail_source)
        assert pool.shutdown(timeout=3)


@pytest.mark.parametrize('persistent', [False, True])
def test_real_coordinators_lend_all_capacity_before_qt_progress_is_delivered(monkeypatch, tmp_path, persistent):
    from PyQt6.QtWidgets import QApplication
    from app_common.file_browser._workers import MetadataLoader
    from app_common.file_browser._thumbnail import ThumbnailLoader, PersistentThumbCacheWorker
    global _APP
    _APP = QApplication.instance() or QApplication([])
    pool = BrowserWorkPool(4, 2)
    (tmp_path / '.superpicky').mkdir()
    paths = [str(tmp_path / name) for name in ('first.jpg', 'second.jpg')]
    thumb = (PersistentThumbCacheWorker(paths, str(tmp_path), work_pool=pool)
             if persistent else ThumbnailLoader(128, 1, work_pool=pool))
    meta = MetadataLoader([str(i) for i in range(32)], object(), work_pool=pool)
    release_thumb = threading.Event()
    release_meta = threading.Event()
    condition = threading.Condition()
    active_meta = set()
    progress = []

    def read(paths):
        with condition:
            active_meta.add(threading.get_ident())
            condition.notify_all()
        release_meta.wait(5)
        return {}, {}, len(paths)

    monkeypatch.setattr(meta, '_read_parse_chunk', read)
    if persistent:
        def generate(task, stop):
            release_thumb.wait(5)
            return task.source_path, 1, 0, 0
        monkeypatch.setattr(thumb, '_process_task', generate)
        thumb.progress_updated.connect(lambda *args: progress.append(args))
    else:
        monkeypatch.setattr(thumb, '_load_single', lambda *args, **kw: release_thumb.wait(5))
        thumb.thumbnail_ready.connect(lambda *args: progress.append(args))
        thumb.enqueue(paths)
    meta.progress_updated.connect(lambda *args: progress.append(args))
    thumb.start()
    meta.start()
    try:
        with condition:
            assert condition.wait_for(lambda: len(active_meta) == 2, timeout=2)
        release_thumb.set()
        # Deliberately do not process Qt events. The coordinator releases demand
        # itself, so all four real pool threads must start reading metadata.
        with condition:
            assert condition.wait_for(lambda: len(active_meta) == 4, timeout=2)
        assert not progress
        if persistent:
            assert thumb.isRunning()  # Idle coordinator must not retain capacity.
    finally:
        release_thumb.set()
        release_meta.set()
        thumb.stop()
        meta.stop()
        assert thumb.wait(3000) and meta.wait(3000)
        assert pool.shutdown(timeout=3)


def test_analysis_actions_use_only_spare_capacity_up_to_their_limit():
    from app_common.file_browser._work_action import CallableAction as _Action

    pool = BrowserWorkPool(6, 2, analysis_workers=10)
    # Capped so metadata keeps its reservation and one thread is always left for thumbnails.
    assert pool.analysis_workers == 3
    condition = threading.Condition()
    running = {'analysis': 0, 'peak': 0}
    release = threading.Event()

    def analyse():
        with condition:
            running['analysis'] += 1
            running['peak'] = max(running['peak'], running['analysis'])
            condition.notify_all()
        assert release.wait(5)
        with condition:
            running['analysis'] -= 1
        return 'analysed'

    try:
        analysis = [pool.submit_action(_Action(analyse), kind=WorkKind.ANALYSIS) for _ in range(8)]
        with condition:
            assert condition.wait_for(lambda: running['analysis'] == 3, timeout=3)
        time.sleep(0.1)
        assert pool.snapshot()['analysis_active'] == 3
        assert pool.snapshot()['analysis_queued'] == 5
        # Metadata and visible thumbnails still run immediately on the remaining threads.
        meta = pool.submit_action(MetadataReadAction(lambda paths: 'meta', ['a']), kind=WorkKind.METADATA)
        thumb = pool.submit(lambda: 'thumb', priority=VISIBLE)
        assert meta.result(timeout=2) == 'meta'
        assert thumb.result(timeout=2) == 'thumb'
        release.set()
        assert [f.result(timeout=5) for f in analysis] == ['analysed'] * 8
        assert running['peak'] == 3
    finally:
        release.set()
        assert pool.shutdown(timeout=5)


def test_queued_analysis_is_cancelled_on_shutdown_and_pool_without_capacity_rejects_it():
    from app_common.file_browser._work_action import CallableAction as _Action

    pool = BrowserWorkPool(4, 2, analysis_workers=1)
    started, release = threading.Event(), threading.Event()

    def analyse():
        started.set()
        assert release.wait(5)
        return 'done'

    first = pool.submit_action(_Action(analyse), kind=WorkKind.ANALYSIS)
    queued = pool.submit_action(_Action(lambda: 'never'), kind=WorkKind.ANALYSIS)
    assert started.wait(2)
    pool.request_shutdown()
    assert queued.cancelled()
    release.set()
    assert first.result(timeout=2) == 'done'
    assert pool.shutdown(timeout=3)

    plain = BrowserWorkPool(3, 2)
    try:
        assert plain.analysis_workers == 0
        with pytest.raises(ValueError):
            plain.submit_action(_Action(lambda: None), kind=WorkKind.ANALYSIS)
    finally:
        assert plain.shutdown(timeout=3)


def test_twelve_analysis_workers_keep_two_metadata_slots_and_one_thumbnail_slot():
    from app_common.file_browser._work_action import CallableAction

    pool = BrowserWorkPool(12, 2, analysis_workers=6)
    original_threads = tuple(pool._threads)
    release = threading.Event()
    entered = threading.Barrier(13)
    metadata_entered = threading.Barrier(3)
    thumbnail_entered = threading.Event()

    def analysis():
        entered.wait(timeout=3)
        assert release.wait(5)

    def metadata():
        metadata_entered.wait(timeout=3)
        assert release.wait(5)

    def thumbnail():
        thumbnail_entered.set()
        assert release.wait(5)

    try:
        assert pool.configure_analysis_workers(12) == 12
        assert tuple(pool._threads[:12]) == original_threads
        assert pool.snapshot()['total'] == 15
        futures = [pool.submit_action(CallableAction(analysis), kind=WorkKind.ANALYSIS) for _ in range(12)]
        entered.wait(timeout=3)
        futures.extend(pool.submit(metadata) for _ in range(2))
        metadata_entered.wait(timeout=3)
        futures.append(pool.submit(thumbnail, priority=VISIBLE))
        assert thumbnail_entered.wait(2)
        state = pool.snapshot()
        assert (state['analysis_active'], state['metadata_active'], state['thumbnail_active']) == (12, 2, 1)
        release.set()
        for future in futures:
            future.result(timeout=3)
    finally:
        release.set()
        assert pool.shutdown(timeout=5)


def test_analysis_reconfiguration_waits_for_next_batch_and_lower_quota_reuses_threads():
    from app_common.file_browser._work_action import CallableAction

    pool = BrowserWorkPool(6, 2, analysis_workers=3)
    first_release, second_release = threading.Event(), threading.Event()
    first_started, second_started = threading.Event(), threading.Event()
    count_condition = threading.Condition()
    count = [0]
    token = pool.begin_producer(WorkKind.ANALYSIS)

    def first():
        first_started.set()
        assert first_release.wait(5)

    def second():
        with count_condition:
            count[0] += 1
            if count[0] == 2:
                second_started.set()
        assert second_release.wait(5)

    try:
        # A coordinator between submit windows still owns its lane budget.
        assert pool.configure_analysis_workers(12) == 3
        assert pool.snapshot()['total'] == 6
        future = pool.submit_action(CallableAction(first), kind=WorkKind.ANALYSIS)
        assert first_started.wait(2)
        assert pool.configure_analysis_workers(12) == 3  # the batch still owns its lanes
        first_release.set()
        future.result(timeout=2)
        with pool._condition:
            assert pool._condition.wait_for(lambda: not pool._active['analysis'], timeout=2)
        pool.end_producer(WorkKind.ANALYSIS, token)
        assert pool.configure_analysis_workers(12) == 12
        expanded_threads = tuple(pool._threads)
        assert pool.configure_analysis_workers(2) == 2
        assert tuple(pool._threads) == expanded_threads
        token = pool.begin_producer(WorkKind.ANALYSIS)
        futures = [pool.submit_action(CallableAction(second), kind=WorkKind.ANALYSIS) for _ in range(6)]
        assert second_started.wait(2)
        assert pool.configure_analysis_workers(12) == 2
        assert pool.snapshot()['analysis_queued'] == 4
        second_release.set()
        for future in futures:
            future.result(timeout=2)
        with pool._condition:
            assert pool._condition.wait_for(lambda: not pool._active['analysis'], timeout=2)
        pool.end_producer(WorkKind.ANALYSIS, token)
        assert pool.configure_analysis_workers(12) == 12
        assert tuple(pool._threads) == expanded_threads
    finally:
        first_release.set()
        second_release.set()
        pool.end_producer(WorkKind.ANALYSIS, token)
        assert pool.shutdown(timeout=5)


def test_standalone_queued_analysis_does_not_block_the_next_batch_quota():
    from app_common.file_browser._work_action import CallableAction

    pool = BrowserWorkPool(4, 2, analysis_workers=1)
    pool.set_thumbnail_mode(False)
    release = threading.Event()
    entered = threading.Barrier(5)

    def metadata():
        entered.wait(timeout=3)
        assert release.wait(5)

    try:
        futures = [pool.submit(metadata) for _ in range(4)]
        entered.wait(timeout=3)
        queued = pool.submit_action(CallableAction(lambda: 'analysis'), kind=WorkKind.ANALYSIS)
        assert pool.snapshot()['analysis_active'] == 0
        assert pool.configure_analysis_workers(12) == 12
        assert pool.snapshot()['total'] == 15
        # Expansion starts the queued standalone action before metadata releases.
        assert queued.result(timeout=2) == 'analysis'
        release.set()
        for future in futures:
            future.result(timeout=2)
    finally:
        release.set()
        assert pool.shutdown(timeout=5)


def test_expansion_preserves_active_metadata_and_still_shuts_down_every_worker():
    pool = BrowserWorkPool(3, 2)
    started, release = threading.Event(), threading.Event()

    def metadata():
        started.set()
        assert release.wait(5)
        return 'original task'

    try:
        future = pool.submit(metadata)
        assert started.wait(2)
        assert pool.configure_analysis_workers(12) == 12
        assert len(pool._threads) == 15
        release.set()
        assert future.result(timeout=2) == 'original task'
        pool.request_shutdown()
        from app_common.file_browser._work_pool import BrowserPoolClosed
        with pytest.raises(BrowserPoolClosed):
            pool.configure_analysis_workers(2)
    finally:
        release.set()
        assert pool.shutdown(timeout=5)
        assert all(not thread.is_alive() for thread in pool._threads)


def test_background_pool_reconfigures_before_testing_initial_zero_capacity():
    from types import SimpleNamespace
    from app_common.file_browser._panel import FileListPanel

    pool = BrowserWorkPool(3, 2)
    panel = SimpleNamespace(_background_shutdown_requested=False, _get_browser_work_pool=lambda: pool)
    try:
        assert FileListPanel.background_work_pool(panel) is None
        assert FileListPanel.background_work_pool(panel, analysis_workers=12) is pool
        assert pool.analysis_workers == 12 and pool.max_workers == 15
        assert FileListPanel.background_work_pool(panel) is pool  # other consumers do not reset it
        assert pool.analysis_workers == 12
    finally:
        assert pool.shutdown(timeout=5)


def test_partial_expansion_failure_keeps_a_usable_pool_and_joins_started_workers(monkeypatch):
    from app_common.file_browser._work_action import CallableAction

    pool = BrowserWorkPool(3, 2)
    real_start = threading.Thread.start
    created = [0]

    def limited_start(thread):
        created[0] += 1
        if created[0] == 2:
            raise RuntimeError('thread resource unavailable')
        return real_start(thread)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, 'start', limited_start)
            with pytest.raises(RuntimeError, match='thread resource unavailable'):
                pool.configure_analysis_workers(12)
        assert pool.snapshot()['total'] == 4
        assert pool.snapshot()['analysis_limit'] == 1
        assert pool.submit_action(CallableAction(lambda: 'still usable'),
                                  kind=WorkKind.ANALYSIS).result(timeout=2) == 'still usable'
        assert pool.submit(lambda: 'metadata').result(timeout=2) == 'metadata'
    finally:
        assert pool.shutdown(timeout=5)
        assert all(not thread.is_alive() for thread in pool._threads)


def test_only_owner_can_expand_the_shared_pool():
    pool = BrowserWorkPool(3, 2)
    try:
        attempt = pool.submit(lambda: pool.configure_analysis_workers(12))
        with pytest.raises(RuntimeError, match='Only the browser owner'):
            attempt.result(timeout=2)
        assert pool.max_workers == 3
    finally:
        assert pool.shutdown(timeout=3)


def test_running_trace_does_not_leave_a_new_twelve_worker_batch_at_the_old_quota():
    from app_common.file_browser._work_action import CallableAction

    pool = BrowserWorkPool(6, 2, analysis_workers=3)
    trace_started, trace_release, batch_release = threading.Event(), threading.Event(), threading.Event()
    condition = threading.Condition()
    entered = [0]
    token = None

    def trace():
        trace_started.set()
        assert trace_release.wait(5)

    def analyse():
        with condition:
            entered[0] += 1
            condition.notify_all()
        assert batch_release.wait(5)

    try:
        trace_future = pool.submit_action(CallableAction(trace), kind=WorkKind.ANALYSIS)
        assert trace_started.wait(2)
        assert pool.configure_analysis_workers(12) == 12
        token = pool.begin_producer(WorkKind.ANALYSIS)
        futures = [pool.submit_action(CallableAction(analyse), kind=WorkKind.ANALYSIS) for _ in range(12)]
        with condition:
            assert condition.wait_for(lambda: entered[0] == 11, timeout=2)
        assert pool.snapshot()['analysis_active'] == 12  # eleven batch actions plus the existing trace
        trace_release.set()
        trace_future.result(timeout=2)
        with condition:
            assert condition.wait_for(lambda: entered[0] == 12, timeout=2)
        assert pool.snapshot()['analysis_active'] == 12
        batch_release.set()
        for future in futures:
            future.result(timeout=2)
    finally:
        trace_release.set()
        batch_release.set()
        pool.end_producer(WorkKind.ANALYSIS, token)
        assert pool.shutdown(timeout=5)


def test_lower_quota_lets_running_standalone_actions_finish_before_starting_more():
    from app_common.file_browser._work_action import CallableAction

    pool = BrowserWorkPool(6, 2, analysis_workers=3)
    releases = [threading.Event() for _ in range(3)]
    entered = threading.Barrier(4)
    next_started = threading.Event()

    def standalone(index):
        entered.wait(timeout=3)
        assert releases[index].wait(5)
        return index

    try:
        running = [pool.submit_action(CallableAction(standalone, index), kind=WorkKind.ANALYSIS)
                   for index in range(3)]
        entered.wait(timeout=3)
        assert pool.configure_analysis_workers(2) == 2
        queued = pool.submit_action(CallableAction(next_started.set), kind=WorkKind.ANALYSIS)
        assert not next_started.wait(.05)
        releases[0].set()
        assert running[0].result(timeout=2) == 0
        with pool._condition:
            assert pool._condition.wait_for(lambda: pool._active['analysis'] == 2, timeout=2)
        assert not next_started.wait(.05)
        releases[1].set()
        assert next_started.wait(2)
        queued.result(timeout=2)
        releases[2].set()
        assert [future.result(timeout=2) for future in running] == [0, 1, 2]
    finally:
        for release in releases:
            release.set()
        assert pool.shutdown(timeout=5)
