"""Shared-clock priority queue with a synchronous, lock-free critical section."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from sigma_kernel.types import CancellationToken, JudgeError, LatencyClass

_LATENCY_RANK: dict[LatencyClass, int] = {"inline": 0, "parallel": 1, "background": 2}


@dataclass(slots=True)
class _Waiter:
    latency: LatencyClass
    payload_size: int
    arrival: float
    needed_by: float | None
    event: asyncio.Event = field(default_factory=asyncio.Event)
    granted: bool = False
    cancelled: bool = False


class JudgeQueue:
    """Concurrency gate that re-ranks waiters when a slot is released.

    Registration, cancellation, and ``leave`` run synchronously with no
    ``await``, so a cancelled waiter cannot leak a slot across an async lock.
    """

    def __init__(
        self,
        concurrency: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_queue_size: int | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        if max_queue_size is not None and max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        self._concurrency = concurrency
        self._clock = clock
        self._max_queue_size = max_queue_size
        self._in_use = 0
        self._waiters: list[_Waiter] = []

    async def enter(
        self,
        *,
        latency: LatencyClass,
        payload_size: int,
        needed_by: float | None = None,
        signal: CancellationToken | None = None,
    ) -> float:
        """Wait for a slot and return how long the caller spent queued, in ms."""
        if signal is not None and signal.is_cancelled():
            raise asyncio.CancelledError
        arrival = self._clock()
        if self._in_use < self._concurrency and not self._has_live_waiter():
            self._in_use += 1
            return 0.0
        if self._max_queue_size is not None and self._live_waiter_count() >= self._max_queue_size:
            raise JudgeError("unavailable", "judge queue is full")
        waiter = _Waiter(
            latency=latency,
            payload_size=payload_size,
            arrival=arrival,
            needed_by=needed_by,
        )
        self._waiters.append(waiter)
        try:
            await waiter.event.wait()
        except asyncio.CancelledError:
            self._release_waiter(waiter)
            raise
        if signal is not None and signal.is_cancelled():
            self._release_waiter(waiter)
            raise asyncio.CancelledError
        return max(0.0, (self._clock() - arrival) * 1000.0)

    def leave(self) -> None:
        """Release one slot or hand it directly to the best live waiter."""
        best: _Waiter | None = None
        best_rank: tuple[int, int, float] | None = None
        for waiter in self._waiters:
            if waiter.cancelled or waiter.granted:
                continue
            rank = self._rank(waiter)
            if best is None or best_rank is None or rank < best_rank:
                best = waiter
                best_rank = rank
        if best is None:
            self._in_use = max(0, self._in_use - 1)
            return
        self._waiters.remove(best)
        best.granted = True
        best.event.set()

    def _release_waiter(self, waiter: _Waiter) -> None:
        waiter.cancelled = True
        if waiter.granted:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
            self.leave()
            return
        if waiter in self._waiters:
            self._waiters.remove(waiter)

    def _rank(self, waiter: _Waiter) -> tuple[int, int, float]:
        latency = waiter.latency
        if waiter.needed_by is not None and self._clock() > waiter.needed_by:
            latency = "background"
        return (_LATENCY_RANK[latency], waiter.payload_size, waiter.arrival)

    def _has_live_waiter(self) -> bool:
        return self._live_waiter_count() > 0

    def _live_waiter_count(self) -> int:
        return sum(1 for waiter in self._waiters if not waiter.cancelled and not waiter.granted)
