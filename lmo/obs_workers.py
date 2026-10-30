"""Off-thread execution for wave-1 observation parsers.

The usage and stream-outcome observers scan every response byte through
pure-Python per-character state machines. Inline on the request handler
thread that costs ~2 ms per KiB of SSE body before the first forwarded
byte, which violates the wave-1 first-byte latency budget (SPEC V07).

This module keeps the parsers byte-identical and moves their execution
onto a small pool of daemon workers:

* observables bind to exactly one queue, preserving per-parser ordering;
* ``call`` tasks coalesce: feeds arriving while a task is still queued or
  in flight join that task's batch instead of adding one queue handoff
  per feed (V07 c16 GIL contention);
* ``finish_async`` publishes the finish result to a continuation that
  runs on the WORKER thread, so the handler never blocks on the parse
  drain (V07 deferred completion);
* ``run_async`` schedules arbitrary finalization after every previously
  queued task for the same handle (same queue, FIFO);
* ``wait_once`` gives teardown paths a bounded barrier on the last async
  finish, preserving exactly-once finalize ordering without sitting on
  the first-byte path;
* callers never read parser state before the done event, so behaviour is
  unchanged apart from the executing thread;
* if the pool cannot start, callers fall back to synchronous parsing.
"""
from __future__ import annotations

import os
import queue
import sys
import threading
from typing import Any, Callable

_QUEUE_ITEM_CAP = 4096  # retained for telemetry comparability; enqueue is unconditional
_TASKS: list["queue.Queue[tuple[Any, ...]]"] = []
_START_LOCK = threading.Lock()
_STARTED = False
_STATS_LOCK = threading.Lock()
_STATS = {"processed": 0, "inline_fallback": 0, "queued": 0, "peak_backlog": 0,
          "coalesced": 0, "async_finish": 0}


class _ObservableHandle:
    """Serialize calls to one parser across pool workers."""

    def __init__(self, target: Any, method: str, *, finish_method: str | None,
                 finish_uses_result: bool) -> None:
        self.target = target
        self.method = method
        self.finish_method = finish_method
        self.finish_uses_result = finish_uses_result
        self.done = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self._q = _TASKS[id(self) % len(_TASKS)] if _TASKS else None
        # Tasks enqueued but not yet completed by a worker. Zero means the
        # caller is the sole owner of the parser state (V07: lets finish()
        # run inline without a handoff wakeup on the critical path).
        self._pending = 0
        self._pending_lock = threading.Lock()
        # Batch of feeds for the queued/in-flight "call" task. Not None only
        # while that task has not been claimed by a worker (V07 coalescing).
        self._batch: list[Any] | None = None

    def _enqueue(self, task: tuple[Any, ...]) -> None:
        assert self._q is not None
        # Always enqueue: an inline fallback after prior enqueues would put
        # two threads on one parser. Backlog is bounded by finish-join
        # timeouts (callers degrade instead of parsing concurrently).
        with self._pending_lock:
            self._pending += 1
        self._q.put(task)
        with _STATS_LOCK:
            _STATS["queued"] += 1
            _STATS["peak_backlog"] = max(_STATS["peak_backlog"], self._q.qsize())

    def call(self, data: Any) -> None:
        if self._q is None:
            raise _InlineFallback()
        with self._pending_lock:
            batch = self._batch
            if batch is not None:
                # A call task is already queued or being drained: joining
                # this feed to its batch keeps per-feed cost at one append
                # instead of a queue handoff + worker dispatch (V07 c16).
                batch.append(data)
                with _STATS_LOCK:
                    _STATS["coalesced"] += 1
                return
            self._batch = [data]
        self._enqueue(("call", self, self._batch))

    def finish(self, *args: Any) -> Any:
        """Run the finish task on the worker and return its result."""
        if self._q is None:
            raise _InlineFallback()
        with self._pending_lock:
            pending = self._pending
        if pending == 0:
            # No call ever reached a worker (or all completed): the caller
            # is the only thread that can touch the parser, so finish runs
            # inline with identical semantics and no scheduling hop.
            if self.finish_method is None:
                return None
            if self.finish_uses_result:
                return getattr(self.target, self.finish_method)(*args)
            getattr(self.target, self.finish_method)(*args)
            return None
        self.done.clear()
        self._enqueue(("finish", self, args))
        if not self.done.wait(timeout=30.0):
            raise _InlineFallback()
        if self.error is not None:
            raise self.error
        return self.result

    def finish_async(self, args: tuple[Any, ...],
                     continuation: Callable[[Any], None] | None) -> bool:
        """Enqueue the finish task; the worker runs ``continuation(result)``.

        Returns True when the finish was queued for a worker. Returns False
        when no task ever reached a worker: the caller is then the sole
        owner of the parser state and must service the finish itself
        (e.g. via :meth:`finish`). Raises ``_InlineFallback`` when no pool
        exists. The handler never blocks on the parse drain (V07).

        At most one async finish may be in flight per handle; the caller
        owns that discipline (finalization is once-per-parser by design).
        """
        if self._q is None:
            raise _InlineFallback()
        with self._pending_lock:
            pending = self._pending
        if pending == 0:
            return False
        self.done.clear()
        with _STATS_LOCK:
            _STATS["async_finish"] += 1
        self._enqueue(("finish_async", self, (args, continuation)))
        return True

    def run_async(self, fn: Callable[[], None]) -> bool:
        """Run ``fn`` on this handle's worker after all its queued tasks.

        The handle is bound to exactly one queue, so FIFO ordering
        guarantees fn observes the effects of every previously enqueued
        call/finish for this parser. Never blocks the caller. Returns
        False when no pool exists (caller may run fn itself).
        """
        if self._q is None:
            return False
        self._enqueue(("run", self, fn))
        return True

    def wait_once(self, timeout: float = 5e-3) -> bool:
        """Bounded barrier on the last async finish (never raises).

        True once the worker finished the finish task AND its continuation;
        False on timeout (callers degrade, e.g. sealed-attempt fallback
        ordering), which keeps teardown off the first-byte path.
        """
        try:
            return self.done.wait(timeout)
        except Exception:
            return False


class _InlineFallback(Exception):
    """Pool unavailable or saturated: run the call on the caller thread."""


def _worker(q: "queue.Queue[tuple[Any, ...]]") -> None:
    while True:
        kind, handle, payload = q.get()
        try:
            if kind == "call":
                with handle._pending_lock:
                    batch = payload
                    handle._batch = None
                for item in batch:
                    getattr(handle.target, handle.method)(item)
            elif kind == "finish":
                args = payload
                if handle.finish_uses_result:
                    handle.result = getattr(handle.target, handle.finish_method)(*args)
                else:
                    getattr(handle.target, handle.finish_method)(*args)
                    handle.result = None
            elif kind == "finish_async":
                args, continuation = payload
                try:
                    if handle.error is not None:
                        # A queued call already failed on this parser:
                        # surface it exactly like the blocking finish join
                        # did, instead of computing a fresh result.
                        raise handle.error
                    if handle.finish_uses_result:
                        handle.result = getattr(handle.target, handle.finish_method)(*args)
                    else:
                        getattr(handle.target, handle.finish_method)(*args)
                        handle.result = None
                    handle.error = None
                except BaseException as exc:  # surface to the joining/waiting caller
                    handle.error = exc
                    handle.result = None
                    continuation = None
                if continuation is not None:
                    try:
                        continuation(handle.result)
                    except BaseException:
                        # Continuation failures must not kill the worker;
                        # callers own degradation and fallback ordering.
                        pass
            else:  # "run"
                try:
                    payload()
                except BaseException:
                    pass
        except BaseException as exc:  # surface on the joining caller
            if kind != "finish_async":
                handle.error = exc
        finally:
            with handle._pending_lock:
                handle._pending -= 1
            with _STATS_LOCK:
                _STATS["processed"] += 1
            if kind in ("finish", "finish_async"):
                handle.done.set()
            q.task_done()


def _default_workers() -> int:
    # Ops knob (V07 GIL-contention tuning): number of parse workers.
    # Default 4; override with LMO_OBS_WORKERS.
    try:
        value = int(os.environ.get("LMO_OBS_WORKERS", "4"))
        return max(1, min(16, value))
    except Exception:
        return 4


def start_pool(workers: int | None = None) -> bool:
    global _STARTED, _TASKS
    with _START_LOCK:
        if _STARTED:
            return True
        if workers is None:
            workers = _default_workers()
        queues: list["queue.Queue[tuple[Any, ...]]"] = []
        for _ in range(workers):
            q: "queue.Queue[tuple[Any, ...]]" = queue.Queue()
            t = threading.Thread(target=_worker, args=(q,), name="obs-parse", daemon=True)
            t.start()
            queues.append(q)
        _TASKS = queues
        _STARTED = True
        # The default 5 ms GIL switch interval makes every pool wakeup (and
        # every finish join) wait multiple scheduler slices when the handler,
        # writers, and workers are all runnable. A small interval keeps
        # observation handoffs off the first-byte critical path (V07).
        try:
            if sys.getswitchinterval() > 0.0005:
                sys.setswitchinterval(0.0005)
        except Exception:
            pass
        return True


def bind(target: Any, method: str, *, finish_method: str | None = None,
         finish_uses_result: bool = False) -> _ObservableHandle:
    if not _STARTED and not start_pool():
        return _ObservableHandle(target, method, finish_method=finish_method,
                                 finish_uses_result=finish_uses_result)
    handle = _ObservableHandle(target, method, finish_method=finish_method,
                               finish_uses_result=finish_uses_result)
    return handle


def stats() -> dict[str, int]:
    with _STATS_LOCK:
        return dict(_STATS)
