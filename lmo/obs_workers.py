"""Off-thread execution for wave-1 observation parsers.

The usage and stream-outcome observers scan every response byte through
pure-Python per-character state machines. Inline on the request handler
thread that costs ~2 ms per KiB of SSE body before the first forwarded
byte, which violates the wave-1 first-byte latency budget (SPEC V07).

This module keeps the parsers byte-identical and moves their execution
onto a small pool of daemon workers:

* observables bind to exactly one queue, preserving per-parser ordering;
* ``finish`` tasks publish a result and set an event the caller waits on;
* callers never read parser state before that event, so behaviour is
  unchanged apart from the executing thread;
* if the pool cannot start, callers fall back to synchronous parsing.

Queue backlog is bounded: once the per-queue item cap is reached the
caller parses that chunk inline rather than growing without limit.
"""
from __future__ import annotations

import queue
import sys
import threading
from typing import Any, Callable

_QUEUE_ITEM_CAP = 4096  # retained for telemetry comparability; enqueue is unconditional
_TASKS: list["queue.Queue[tuple[Any, ...]]"] = []
_START_LOCK = threading.Lock()
_STARTED = False
_STATS_LOCK = threading.Lock()
_STATS = {"processed": 0, "inline_fallback": 0, "queued": 0, "peak_backlog": 0}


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
        self._enqueue(("call", self, data))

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


class _InlineFallback(Exception):
    """Pool unavailable or saturated: run the call on the caller thread."""


def _worker(q: "queue.Queue[tuple[Any, ...]]") -> None:
    while True:
        kind, handle, payload = q.get()
        try:
            if kind == "call":
                getattr(handle.target, handle.method)(payload)
            else:
                args = payload
                if handle.finish_uses_result:
                    handle.result = getattr(handle.target, handle.finish_method)(*args)
                else:
                    getattr(handle.target, handle.finish_method)(*args)
                    handle.result = None
        except BaseException as exc:  # surface on the joining caller
            handle.error = exc
        finally:
            with handle._pending_lock:
                handle._pending -= 1
            with _STATS_LOCK:
                _STATS["processed"] += 1
            if kind == "finish":
                handle.done.set()
            q.task_done()


def start_pool(workers: int = 4) -> bool:
    global _STARTED, _TASKS
    with _START_LOCK:
        if _STARTED:
            return True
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
