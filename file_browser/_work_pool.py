# -*- coding: utf-8 -*-
"""One bounded priority pool per browser, shared across directory generations."""
from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
import heapq
import itertools
import threading
import time

from app_common.file_browser._work_action import WorkerAction, CallableAction
from app_common.file_browser._work_policy import BrowserWorkPolicy, WorkKind
from app_common.log import get_logger
from app_common.exif_io.exiftool_runner import exiftool_worker_session, exiftool_read_request
from app_common.superviewer_user_options import BIRD_SHARPNESS_WORKERS_MAX

_log = get_logger('file_browser.pool')
VISIBLE = 0
PREFETCH = 10
PERSISTENT = 20
METADATA = 30


class BrowserPoolClosed(RuntimeError):
    """A coordinator raced with its owner stopping the browser."""


@dataclass(order=True)
class _Job:
    priority: int
    sequence: int
    future: Future = field(compare=False)
    action: WorkerAction = field(compare=False)
    queued_at: float = field(default_factory=time.monotonic, compare=False)


class BrowserWorkPool:
    """Homogeneous action executors; policy owns priorities and concurrency quotas.

    Coordinators keep a demand lease while producing bounded windows of actions.
    Completing/releasing the last action wakes every idle worker immediately;
    redistribution does not wait for a GUI progress callback.
    """
    def __init__(self, max_workers: int, metadata_workers: int = 2, analysis_workers: int = 0):
        self.metadata_workers = max(2, int(metadata_workers))
        self.max_workers = max(self.metadata_workers + 1, int(max_workers))
        self.thumbnail_workers = self.max_workers - self.metadata_workers
        self._condition = threading.Condition()
        kinds = [kind.value for kind in WorkKind]
        self._queues = {kind: [] for kind in kinds}
        self._active = {kind: 0 for kind in kinds}
        self._sequence = itertools.count()
        self._closed = False
        self._thumbnail_mode = True
        self._seen = {kind: False for kind in kinds}
        self._producers = {kind: set() for kind in kinds}
        self._policy = BrowserWorkPolicy(self.max_workers, self.metadata_workers, analysis_workers)
        self.analysis_workers = self._policy.analysis_limit
        self._threads = []
        self._owner = threading.get_ident()
        self._completed = 0
        self._max_queue_ms = 0.0
        self._max_run_ms = 0.0
        try:
            self._start_workers(self.max_workers)
        except BaseException:
            # 构造失败时调用方拿不到池对象，必须在这里回收已经启动的线程。
            self.shutdown()
            raise
        _log.info('[browser.pool] started total=%s metadata_reserved=%s thumbnails=%s analysis_limit=%s',
                  self.max_workers, self.metadata_workers, self.thumbnail_workers, self.analysis_workers)

    def _start_workers(self, target):
        for index in range(len(self._threads), target):
            worker = threading.Thread(target=self._run,
                                      name=f'browser-worker-{index + 1}', daemon=True)
            worker.start()
            self._threads.append(worker)

    def configure_analysis_workers(self, workers: int) -> int:
        """Apply a next-batch quota without replacing a live pool; return its actual limit.

        An analysis producer owns its lane budget even between submitted windows.
        Only that producer lease prevents reconfiguration. Standalone preview or
        trace actions have no fixed lane budget: they keep running when the quota
        changes, and queued actions follow the new quota. The caller tries again
        for the next batch; no delayed change can alter a running producer's budget.
        Thread capacity only grows, bounded by the largest requested quota plus
        browsing reservations. Lower quotas reuse those threads without retiring
        any worker or closing its ExifTool session during unrelated browser work.
        """
        if threading.get_ident() != self._owner:
            raise RuntimeError('Only the browser owner may configure its worker pool')
        requested = max(0, min(BIRD_SHARPNESS_WORKERS_MAX, int(workers)))
        with self._condition:
            if self._closed:
                raise BrowserPoolClosed('Browser worker pool is closed')
            if self._producers['analysis']:
                return self.analysis_workers
            target = max(self.max_workers, requested + self.metadata_workers + 1)
            try:
                self._start_workers(target)
            finally:
                # If the OS cannot create another thread, retain every started
                # worker and an honest capacity; the creation error still reaches
                # the caller. Existing metadata/thumbnail jobs remain intact.
                self.max_workers = len(self._threads)
                self.thumbnail_workers = self.max_workers - self.metadata_workers
                self._policy = BrowserWorkPolicy(self.max_workers, self.metadata_workers, requested)
                self.analysis_workers = self._policy.analysis_limit
                self._condition.notify_all()
            _log.info('[browser.pool] configured total=%s metadata_reserved=%s analysis_limit=%s',
                      self.max_workers, self.metadata_workers, self.analysis_workers)
            return self.analysis_workers

    def set_thumbnail_mode(self, enabled: bool):
        with self._condition:
            if self._thumbnail_mode == bool(enabled):
                return
            if enabled and not self._thumbnail_mode:
                self._seen['thumbnail'] = False
            self._thumbnail_mode = bool(enabled)
            self._condition.notify_all()

    def is_worker_thread(self):
        """Whether the caller already owns one of this pool's execution slots."""
        return threading.current_thread() in self._threads

    def begin_producer(self, kind: WorkKind):
        kind = WorkKind(kind)
        token = object()
        with self._condition:
            if self._closed:
                raise BrowserPoolClosed('Browser worker pool is closed')
            self._producers[kind].add(token)
            self._condition.notify_all()
        return token

    def end_producer(self, kind: WorkKind, token):
        if token is None:
            return
        with self._condition:
            self._producers[kind].discard(token)
            self._seen[kind] = True
            self._condition.notify_all()

    def submit_action(self, action: WorkerAction, *, kind: WorkKind, priority=METADATA):
        if not isinstance(action, WorkerAction):
            raise TypeError('Expected WorkerAction')
        kind = WorkKind(kind)
        future = Future()
        with self._condition:
            if self._closed:
                raise BrowserPoolClosed('Browser worker pool is closed')
            if kind == WorkKind.ANALYSIS and self.analysis_workers <= 0:
                raise ValueError('This pool has no analysis capacity')
            self._seen[kind] = True
            heapq.heappush(self._queues[kind], _Job(priority, next(self._sequence), future, action))
            # 同构线程可执行任意一种 action。新增一项只需唤醒一个线程，配额释放时再广播。
            self._condition.notify()
        return future

    def submit(self, function, *args, priority=METADATA, cancelled=lambda: False, **kwargs):
        # Compatibility adapter; production browser coordinators submit concrete actions.
        return self.submit_action(CallableAction(function, *args, cancelled=cancelled, **kwargs),
                                  kind=WorkKind.METADATA if priority == METADATA else WorkKind.THUMBNAIL,
                                  priority=priority)

    @staticmethod
    def _cancel(future):
        # 只在任务从队列移除时调用一次，也要通知已由调用方直接 cancel 的 Future。
        if future.cancel():
            # Future.wait() also needs the cancellation notification normally
            # supplied by an executor worker picking the cancelled work item.
            future.set_running_or_notify_cancel()

    def reprioritize(self, future, priority):
        with self._condition:
            for job in self._queues['thumbnail']:
                if job.future is future:
                    job.priority = priority
                    heapq.heapify(self._queues['thumbnail'])
                    self._condition.notify_all()
                    return

    def cancel(self, future):
        with self._condition:
            if future.running() or (future.done() and not future.cancelled()):
                return
            # 滚动时旧预取可能一直排在新可见项后面，立即撤出，释放任务引用及需求额度。
            for queue in self._queues.values():
                for index, job in enumerate(queue):
                    if job.future is future:
                        queue.pop(index)
                        heapq.heapify(queue)
                        self._cancel(future)
                        self._condition.notify_all()
                        return

    def cancel_pending(self):
        """Purge cancelled generations without waiting behind a slow decode."""
        with self._condition:
            removed = []
            for queue in self._queues.values():
                kept = []
                for job in queue:
                    if job.future.cancelled() or job.action.is_cancelled():
                        removed.append(job.future)
                    else:
                        kept.append(job)
                if len(kept) != len(queue):
                    # _take 在取消堆顶时可能通过回调重入这里。原地更新，避免它再遍历旧堆。
                    queue[:] = kept
                    heapq.heapify(queue)
            # cancel 会同步调用 done 回调。先撤出整批，避免回调重入时重复取消或丢失新任务。
            for future in removed:
                self._cancel(future)
            self._condition.notify_all()

    def _demand(self, kind):
        # Initial hints reserve capacity before delayed producers submit their first job.
        initial = not self._seen[kind] and (kind == 'metadata' or (kind == 'thumbnail' and self._thumbnail_mode))
        return bool(initial or self._producers[kind] or self._queues[kind] or self._active[kind])

    def _take(self):
        while True:
            if self._closed:
                return None, None
            for queue in self._queues.values():
                while queue and (queue[0].future.cancelled() or queue[0].action.is_cancelled()):
                    self._cancel(heapq.heappop(queue).future)
            kind = self._policy.choose(self._active, self._queues,
                                       thumbnail_demand=self._demand('thumbnail'),
                                       metadata_demand=self._demand('metadata'))
            if kind is not None:
                job = heapq.heappop(self._queues[kind])
                if not job.future.set_running_or_notify_cancel():
                    continue
                self._active[kind] += 1
                return kind, job
            # 空池不轮询；仅有排队任务时兼容只翻转取消标记、没有显式通知的调用者。
            self._condition.wait(0.05 if any(self._queues.values()) else None)

    def _run(self):
        # An ExifTool session belongs to one actual pool thread, not one batch.
        # Threads can therefore read concurrently and reuse their own process.
        with exiftool_worker_session():
            while True:
                with self._condition:
                    kind, job = self._take()
                if job is None:
                    return
                started = time.monotonic()
                wait_ms = (started - job.queued_at) * 1000
                try:
                    context = exiftool_read_request(lambda: self._closed or job.action.is_cancelled(), timeout=20)
                    with context:
                        value = job.action.execute()
                    job.future.set_result(value)
                    del value
                except BaseException as exc:
                    job.future.set_exception(exc)
                finally:
                    run_ms = (time.monotonic() - started) * 1000
                    with self._condition:
                        self._active[kind] -= 1
                        self._completed += 1
                        self._max_queue_ms = max(self._max_queue_ms, wait_ms)
                        self._max_run_ms = max(self._max_run_ms, run_ms)
                        if kind == WorkKind.ANALYSIS or not self._demand(kind):
                            self._condition.notify_all()
                    if run_ms >= 2000:
                        _log.info('[browser.pool] slow_task kind=%s queue_ms=%.1f run_ms=%.1f', kind, wait_ms, run_ms)
                    # 下一次 _take 可能长期休眠，不能让每个空闲线程都持有上次的加载器和目录数据。
                    del job

    def snapshot(self):
        with self._condition:
            return dict(total=self.max_workers, metadata_reserved=self.metadata_workers,
                        metadata_active=self._active['metadata'], thumbnail_active=self._active['thumbnail'],
                        metadata_queued=len(self._queues['metadata']), thumbnail_queued=len(self._queues['thumbnail']),
                        analysis_limit=self.analysis_workers, analysis_active=self._active['analysis'],
                        analysis_queued=len(self._queues['analysis']),
                        metadata_demand=self._demand('metadata'), thumbnail_demand=self._demand('thumbnail'),
                        completed=self._completed, max_queue_ms=self._max_queue_ms, max_run_ms=self._max_run_ms)

    def request_shutdown(self):
        if threading.get_ident() != self._owner:
            raise RuntimeError('Only the browser owner may close its worker pool')
        with self._condition:
            self._closed = True
            removed = [job.future for queue in self._queues.values() for job in queue]
            for queue in self._queues.values():
                queue.clear()
            for future in removed:
                self._cancel(future)
            self._condition.notify_all()

    def is_finished(self):
        return all(not thread.is_alive() for thread in self._threads)

    def shutdown(self, timeout=None):
        self.request_shutdown()
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        for thread in self._threads:
            thread.join(None if deadline is None else max(0, deadline - time.monotonic()))
        return self.is_finished()
