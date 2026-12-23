"""Priority decode pool — short WSPR periods preempt long ones.

Every WSPR cycle, many decode jobs land on the executor at once: at the
top of the hour a single minute boundary completes W2 + F2 (120 s),
F5 (300 s), F15 (900 s) AND F30 (1800 s) across every enabled band.
A plain ``ThreadPoolExecutor`` runs them first-come-first-served, so a
handful of memory-heavy, slow F30 decodes can occupy every worker
thread while the time-critical 2-minute W2 decodes wait behind them —
and a W2 that doesn't finish inside its ~110 s window is effectively
lost (its spots spill into the wrong cycle, which is the "uploads at
weird times / chaos" an operator sees).

This pool fixes the ordering the way the operator asked for it:

  * **Short periods always run first.**  An idle worker takes the
    shortest-period job available; a long (>= ``LONG_PERIOD_SECONDS``)
    job is only ever started when there is NO shorter job waiting.  So
    every 2-minute decode in a cycle drains before any F15/F30 begins.

  * **Short decodes can be spread out (opt-in).**  At each even minute
    every band's 2-minute decode lands at once, and with one worker per
    CPU they all run together for a few seconds — on AC0G-B4, 2026-12-20,
    up to 8 wsprd in the first 5 s, on top of FT8's :00 slot.
    ``max_short_inflight`` caps how many 2- and 5-minute decodes run at
    once, so the same work spreads across the cycle instead of stacking
    in its first seconds (psk-recorder did the same for FT8/FT4 by
    letting one resident jt9 decode a group of bands in turn).  Jobs
    with no period (WAV writes) never count against it.  Off by default.

  * **Long decodes can't monopolise the pool.**  At most
    ``max_long_inflight`` long jobs run at once; the remaining workers
    are reserved so a short decode arriving mid-F30-wave starts
    immediately instead of queueing behind the long jobs.  This is the
    per-process complement to the host-wide F15/F30 memory semaphore in
    ``host_slot.py`` (which bounds long-decode memory ACROSS instances);
    here we bound how many of THIS process's workers a long decode may
    hold so short work is never starved.

Only the slice of ``concurrent.futures.ThreadPoolExecutor`` that
wspr-recorder actually uses is implemented: ``submit(fn, request)``
returning a ``Future``, ``shutdown(wait=, cancel_futures=)``, the
``_max_workers`` attribute, and a ``pending()`` count for status.  The
job's priority is read from the first positional arg's
``period_seconds`` attribute (the ``DecodeRequest``); anything without
one sorts as highest priority (runs ASAP), so non-decode callers are
unaffected.
"""

from __future__ import annotations

import heapq
import logging
import os
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable, List, Optional, Tuple


logger = logging.getLogger(__name__)


# A decode whose period is >= this many seconds is "long": memory-heavy
# (43 MB F15 / 86 MB F30 float32 slices) and slow.  F5 (300 s) and the
# 2-minute modes stay "short".  Matches the host_slot.py threshold so
# the per-process reservation and the host-wide semaphore agree on which
# decodes are the expensive ones.
# WSPR_DECODE_LONG_MIN_PERIOD=300 makes F5 long too, for small hosts where
# two concurrent F5 jt9s (~50 MB each) are the cycle-end memory peak.
LONG_PERIOD_SECONDS = int(os.environ.get("WSPR_DECODE_LONG_MIN_PERIOD") or 900)


# Sentinel pushed once per worker to unblock the take loop at shutdown.
_SHUTDOWN = object()


class PriorityDecodePool:
    """Thread pool that runs shorter-period decodes before longer ones.

    Args:
        max_workers: total worker threads.
        max_long_inflight: max long (>= LONG_PERIOD_SECONDS) jobs that may
            run concurrently.  The rest of the workers stay available for
            short jobs.  Clamped to ``[1, max_workers]``.
        max_short_inflight: max short decodes (0 < period <
            LONG_PERIOD_SECONDS) that may run concurrently.  None (the
            default) means no cap beyond the worker count.  While short
            decodes wait for a slot, no long decode starts: short work
            still drains first.
        thread_name_prefix: prefix for worker thread names.
    """

    def __init__(
        self,
        max_workers: int,
        *,
        max_long_inflight: Optional[int] = None,
        max_short_inflight: Optional[int] = None,
        thread_name_prefix: str = "decode",
    ) -> None:
        self._max_workers = max(1, int(max_workers))
        if max_long_inflight is None:
            # Default: leave at least one worker for short decodes; never
            # let long jobs take more than half the pool.
            max_long_inflight = max(1, self._max_workers // 2)
        self._max_long_inflight = max(1, min(int(max_long_inflight), self._max_workers))
        self._max_short_inflight = (
            None if max_short_inflight is None
            else max(1, min(int(max_short_inflight), self._max_workers)))
        self._short_inflight = 0

        # Two heaps under one lock/condition.  Short jobs are strictly
        # preferred, so an idle worker always empties ``_short`` before
        # it will even look at ``_long``.  Each entry is
        # ``(period_seconds, seq, fn, args, kwargs, future)``; ``seq`` is
        # a monotonic counter giving FIFO order within an equal period.
        self._short: List[Tuple] = []
        self._long: List[Tuple] = []
        self._seq = 0
        self._long_inflight = 0
        self._running = 0            # jobs a worker has picked up and not finished
        self._shutdown = False

        self._cond = threading.Condition()

        self._workers: List[threading.Thread] = []
        for i in range(self._max_workers):
            t = threading.Thread(
                target=self._worker_loop,
                name=f"{thread_name_prefix}_{i}",
                daemon=True,
            )
            t.start()
            self._workers.append(t)

    # -- public ThreadPoolExecutor-compatible surface ---------------------

    def submit(self, fn: Callable, *args: Any, **kwargs: Any) -> Future:
        """Schedule ``fn(*args, **kwargs)``; returns a Future.

        Priority comes from ``args[0].period_seconds`` when present (the
        DecodeRequest); jobs without it sort as shortest (run ASAP).
        """
        future: Future = Future()
        period = self._period_of(args)
        with self._cond:
            if self._shutdown:
                raise RuntimeError("submit after shutdown")
            self._seq += 1
            # The enqueue time rides along so backlog_snapshot() can say how
            # long the oldest queued job has waited — the one number that
            # separates "busy" from "falling behind" (see backlog_monitor).
            entry = (period, self._seq, fn, args, kwargs, future, time.monotonic())
            if period >= LONG_PERIOD_SECONDS:
                heapq.heappush(self._long, entry)
            else:
                heapq.heappush(self._short, entry)
            # One waiter is enough to pick up one new job.
            self._cond.notify()
        return future

    def pending(self) -> int:
        """Jobs queued but not yet picked up by a worker."""
        with self._cond:
            return len(self._short) + len(self._long)

    def backlog_snapshot(self) -> dict:
        """Queue depth, age of the oldest queued job, and jobs in flight.

        ``oldest_wait_s`` is the decode-backlog signal: a job that has
        waited longer than its own period means the pool did not drain one
        cycle's work within a cycle, so the backlog can only grow.
        """
        now = time.monotonic()
        with self._cond:
            enq = [e[6] for e in self._short] + [e[6] for e in self._long]
            return {
                "queued": len(self._short) + len(self._long),
                "queued_short": len(self._short),
                "queued_long": len(self._long),
                "oldest_wait_s": (now - min(enq)) if enq else 0.0,
                "running": self._running,
                "workers": self._max_workers,
            }

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        with self._cond:
            self._shutdown = True
            if cancel_futures:
                for entry in self._short + self._long:
                    fut = entry[5]
                    fut.cancel()
                self._short.clear()
                self._long.clear()
            # Wake every worker so each can observe shutdown and exit.
            self._cond.notify_all()
        if wait:
            for t in self._workers:
                t.join()

    @property
    def max_workers(self) -> int:
        return self._max_workers

    # -- internals --------------------------------------------------------

    @staticmethod
    def _period_of(args: tuple) -> int:
        if args:
            p = getattr(args[0], "period_seconds", None)
            if isinstance(p, int):
                return p
        return 0

    def _take_next(self):
        """Block until a runnable job is available; return its entry.

        Short jobs are always runnable.  A long job is runnable only
        while ``_long_inflight < _max_long_inflight`` — otherwise it
        stays queued and the worker waits (for a new short job, or for a
        running long job to finish and free a long slot).  Returns
        ``_SHUTDOWN`` when the pool is shutting down and no runnable work
        remains for this worker.
        """
        with self._cond:
            while True:
                if self._short:
                    top = self._short[0][0]
                    if top <= 0 or self._short_slot_free():
                        entry = heapq.heappop(self._short)
                        if top > 0:
                            self._short_inflight += 1
                        return entry
                    # Short decodes wait for a slot (a running one frees it
                    # and notifies, at shutdown too); a long one must not
                    # jump ahead of them.
                    self._cond.wait()
                    continue
                if self._long and self._long_inflight < self._max_long_inflight:
                    entry = heapq.heappop(self._long)
                    self._long_inflight += 1
                    return entry
                if self._shutdown:
                    # Drain remaining short work above first; once short is
                    # empty (and long is either empty or slot-capped) we
                    # let workers exit.  cancel_futures=False keeps any
                    # capped long jobs — but at shutdown we don't strand
                    # them: run them past the cap so wait=True can drain.
                    if self._long:
                        entry = heapq.heappop(self._long)
                        self._long_inflight += 1
                        return entry
                    return _SHUTDOWN
                self._cond.wait()

    def _short_slot_free(self) -> bool:
        return (self._max_short_inflight is None
                or self._short_inflight < self._max_short_inflight)

    def _worker_loop(self) -> None:
        while True:
            entry = self._take_next()
            if entry is _SHUTDOWN:
                return
            period, _seq, fn, args, kwargs, future, _t_enq = entry
            is_long = period >= LONG_PERIOD_SECONDS
            is_short = 0 < period < LONG_PERIOD_SECONDS
            if not future.set_running_or_notify_cancel():
                # Future was cancelled before we started it.
                if is_long:
                    self._release_long()
                if is_short:
                    self._release_short()
                continue
            with self._cond:
                self._running += 1
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 — mirror Future semantics
                future.set_exception(exc)
                # band_recorder ignores the Future, so surface a breadcrumb.
                logger.debug("decode job raised: %s", exc, exc_info=True)
            else:
                future.set_result(result)
            finally:
                with self._cond:
                    self._running -= 1
                if is_long:
                    self._release_long()
                if is_short:
                    self._release_short()

    def _release_short(self) -> None:
        with self._cond:
            if self._short_inflight > 0:
                self._short_inflight -= 1
            # notify_all: at shutdown every worker parked on the cap must
            # wake to see the queue empty and exit, or join() hangs.
            self._cond.notify_all()

    def _release_long(self) -> None:
        with self._cond:
            if self._long_inflight > 0:
                self._long_inflight -= 1
            # A freed long slot may make a queued long job runnable.
            self._cond.notify()


# Concurrent short (2- and 5-minute) decodes when WSPR_DECODE_SHORT_SLOTS is
# unset.  2 since v3.100 (Michael, 2026-12-21); 0 in the env turns the cap off.
DEFAULT_SHORT_SLOTS = 2


def build_decode_pool() -> "PriorityDecodePool":
    """Construct the pool sized from CPU affinity + env overrides.

    Worker count: ``WSPR_DECODE_WORKERS`` if set, else ALL the CPUs in
    this process's affinity set.  The systemd drop-in already pins the
    recorder off radiod's reserved cores, so the affinity set is exactly
    "the CPUs we're allowed to use" — and with no other significant load
    on the host there's no reason to leave any idle; we want every
    2-minute decode in a cycle to finish well inside the 110 s window.
    Long-decode concurrency: ``WSPR_DECODE_LONG_SLOTS`` if set, else half
    the workers — the rest stay reserved for short decodes.  Per-job
    memory is bounded elsewhere — F15/F30 slices are deferred until the
    host-wide slot is acquired (see host_slot.py / band_recorder.py) —
    so the worker count drives CPU use, not peak RSS.
    """
    try:
        allowed = len(os.sched_getaffinity(0))
    except AttributeError:                       # non-Linux
        allowed = os.cpu_count() or 4
    workers_env = os.environ.get("WSPR_DECODE_WORKERS")
    if workers_env:
        workers = max(2, int(workers_env))
    else:
        workers = max(2, allowed)
    long_env = os.environ.get("WSPR_DECODE_LONG_SLOTS")
    long_slots = int(long_env) if long_env else None
    # WSPR_DECODE_SHORT_SLOTS caps concurrent 2- and 5-minute decodes, which
    # spreads the even-minute wave across the cycle.  Unset: 2 (on since
    # v3.100).  0: no cap.
    short_env = os.environ.get("WSPR_DECODE_SHORT_SLOTS")
    short_n = int(short_env) if short_env else DEFAULT_SHORT_SLOTS
    short_slots = short_n if short_n > 0 else None
    pool = PriorityDecodePool(
        workers,
        max_long_inflight=long_slots,
        max_short_inflight=short_slots,
        thread_name_prefix="wav_decoder",
    )
    logger.info(
        "decode pool: %d workers, <=%d concurrent long (>=%ds) decodes, "
        "<=%s concurrent short; short periods run first",
        pool.max_workers, pool._max_long_inflight, LONG_PERIOD_SECONDS,
        pool._max_short_inflight or "no cap",
    )
    return pool
