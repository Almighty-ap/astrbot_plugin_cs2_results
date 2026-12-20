"""Fair priority scheduling, sliding-window RPM limiting, and challenge backoff.

All state transitions in :class:`FairPriorityGate` run synchronously on a single
asyncio event loop without an ``asyncio.Lock`` so task cancellation can never
deadlock or leave ``_active`` stuck ``True``.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal

FetchPriority = Literal["live", "user", "scan", "warm"]

PRIORITY_LIVE: FetchPriority = "live"
PRIORITY_USER: FetchPriority = "user"
PRIORITY_SCAN: FetchPriority = "scan"
PRIORITY_WARM: FetchPriority = "warm"

# ``live`` and ``user`` intentionally share top tier (rank 0) so interactive
# user queries can never starve live match polling.
PRIORITY_RANK: dict[FetchPriority, int] = {
    PRIORITY_LIVE: 0,
    PRIORITY_USER: 0,
    PRIORITY_SCAN: 1,
    PRIORITY_WARM: 2,
}


def normalize_priority(value: FetchPriority | str) -> FetchPriority:
    """Validate and normalize a fetch priority literal."""
    if value not in PRIORITY_RANK:
        allowed = ", ".join(PRIORITY_RANK)
        raise ValueError(f"unknown fetch priority {value!r}; expected one of {allowed}")
    return value  # type: ignore[return-value]


@dataclass(eq=False, slots=True)
class _Waiter:
    priority: FetchPriority
    sequence: int
    grant_snapshot: int
    future: asyncio.Future[None]
    granted: bool = False


class FairPriorityGate:
    """Cancellation-safe, starvation-resistant single-owner navigation gate.

    Design invariants:
    - ``live`` and ``user`` share rank ``0`` and tie-break by FIFO arrival order.
    - ``scan`` (rank 1) and ``warm`` (rank 2) age up by one rank every
      ``age_grants`` grants so background work cannot starve indefinitely.
    - ``user`` requests may consume up to ``user_burst_limit`` short-burst slots
      inside an active ``min_gap`` interval WITHOUT advancing ``_next_grant_at``,
      guaranteeing that a burst of user commands can never push ``live`` polls
      backward indefinitely.
    - Zero ``await`` statements occur in cleanup or cancellation paths; every
      critical section executes atomically between event-loop yield points.
    """

    def __init__(
        self,
        min_gap: float = 0.0,
        *,
        age_grants: int = 4,
        user_burst_limit: int = 2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_gap = max(0.0, float(min_gap))
        self._age_grants = max(1, int(age_grants))
        self._user_burst_limit = max(0, int(user_burst_limit))
        self._clock = clock

        self._waiters: list[_Waiter] = []
        self._active = False
        self._closed = False
        self._sequence = 0
        self._grant_count = 0
        self._next_grant_at = 0.0
        self._user_burst_used = 0
        self._dispatch_timer: asyncio.TimerHandle | None = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def queued(self) -> int:
        return sum(1 for w in self._waiters if not w.future.done())

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def min_gap(self) -> float:
        return self._min_gap

    def _effective_rank(self, waiter: _Waiter) -> int:
        base = PRIORITY_RANK[waiter.priority]
        if base == 0:
            return 0
        grants_waited = max(0, self._grant_count - waiter.grant_snapshot)
        age_levels = grants_waited // self._age_grants
        return max(0, base - age_levels)

    def _cancel_timer(self) -> None:
        if self._dispatch_timer is not None:
            self._dispatch_timer.cancel()
            self._dispatch_timer = None

    def _timer_dispatch(self) -> None:
        self._dispatch_timer = None
        self._dispatch()

    def _schedule_timer(self, delay: float) -> None:
        if self._dispatch_timer is not None:
            return
        loop = asyncio.get_running_loop()
        self._dispatch_timer = loop.call_later(max(0.0, delay), self._timer_dispatch)

    def _dispatch(self) -> None:
        if self._active or self._closed:
            return
        self._waiters[:] = [w for w in self._waiters if not w.future.done()]
        if not self._waiters:
            self._cancel_timer()
            return

        now = self._clock()
        gap_ready = now >= self._next_grant_at

        if gap_ready:
            # Scheduled slot is open: pick fairly across all tiers (live & user
            # share rank 0 and run strictly in arrival order).
            waiter = min(
                self._waiters,
                key=lambda w: (self._effective_rank(w), w.sequence),
            )
            self._cancel_timer()
            self._waiters.remove(waiter)
            self._active = True
            self._grant_count += 1
            self._user_burst_used = 0
            self._next_grant_at = now + self._min_gap
            waiter.granted = True
            waiter.future.set_result(None)
            return

        # Inside a min_gap interval: allow a bounded user-burst grace ONLY when
        # burst budget remains, WITHOUT advancing ``_next_grant_at`` so live
        # requests still fire right on schedule.
        if self._user_burst_used < self._user_burst_limit:
            user_waiters = [w for w in self._waiters if w.priority == PRIORITY_USER]
            if user_waiters:
                waiter = min(user_waiters, key=lambda w: w.sequence)
                self._waiters.remove(waiter)
                self._active = True
                self._grant_count += 1
                self._user_burst_used += 1
                waiter.granted = True
                waiter.future.set_result(None)
                return

        # Wait until the scheduled gap expires.
        self._schedule_timer(self._next_grant_at - now)

    async def acquire(self, priority: FetchPriority | str) -> None:
        normalized = normalize_priority(priority)
        if self._closed:
            raise RuntimeError("priority gate is closed")
        loop = asyncio.get_running_loop()
        self._sequence += 1
        waiter = _Waiter(
            priority=normalized,
            sequence=self._sequence,
            grant_snapshot=self._grant_count,
            future=loop.create_future(),
        )
        self._waiters.append(waiter)
        self._dispatch()
        try:
            await waiter.future
        except asyncio.CancelledError:
            # Purely synchronous cleanup: zero ``await`` points, zero deadlock.
            if waiter.granted:
                self._active = False
                self._dispatch()
            elif waiter in self._waiters:
                self._waiters.remove(waiter)
                if not self._waiters:
                    self._cancel_timer()
            raise

    def release(self) -> None:
        """Release the gate synchronously and dispatch the next eligible waiter."""
        if not self._active:
            raise RuntimeError("priority gate released without an owner")
        self._active = False
        self._dispatch()

    def close(self) -> None:
        """Cancel pending dispatch timers and fail all queued waiters."""
        self._closed = True
        self._cancel_timer()
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.future.done():
                waiter.future.cancel()

    @asynccontextmanager
    async def slot(self, priority: FetchPriority | str) -> AsyncIterator[None]:
        await self.acquire(priority)
        try:
            yield
        finally:
            self.release()


class RpmLimiter:
    """Sliding-window requests-per-minute limiter for outbound HLTV traffic."""

    def __init__(
        self,
        rpm_limit: int = 60,
        *,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limit = max(1, int(rpm_limit))
        self._window = max(0.01, float(window_seconds))
        self._clock = clock
        self._timestamps: deque[float] = deque()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def window_seconds(self) -> float:
        return self._window

    def _evict(self, now: float) -> None:
        cutoff = now - self._window
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def used_in_window(self) -> int:
        self._evict(self._clock())
        return len(self._timestamps)

    def remaining(self) -> int:
        return max(0, self._limit - self.used_in_window())

    def reset(self) -> None:
        self._timestamps.clear()

    async def acquire(self) -> None:
        """Wait until one request fits inside the sliding RPM window, then record it."""
        while True:
            now = self._clock()
            self._evict(now)
            if len(self._timestamps) < self._limit:
                self._timestamps.append(now)
                return
            wait_seconds = (self._timestamps[0] + self._window) - now
            await asyncio.sleep(max(0.01, wait_seconds))


class ChallengeBackoff:
    """Exponential cooldown tracker after upstream Cloudflare / WAF blocks.

    Default schedule with ``base_minutes=5, max_minutes=60``:
    ``5 -> 10 -> 20 -> 40 -> 60`` minutes (with optional jitter).
    """

    def __init__(
        self,
        *,
        base_minutes: float = 5.0,
        max_minutes: float = 60.0,
        jitter: tuple[float, float] = (0.85, 1.15),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_seconds = max(1.0, float(base_minutes) * 60.0)
        self._max_seconds = max(self._base_seconds, float(max_minutes) * 60.0)
        lo, hi = jitter
        self._jitter = (min(lo, hi), max(lo, hi))
        self._clock = clock
        self._streak = 0
        self._until = 0.0

    @property
    def streak(self) -> int:
        return self._streak

    @property
    def is_active(self) -> bool:
        return self.remaining_seconds() > 0.0

    def remaining_seconds(self) -> float:
        return max(0.0, self._until - self._clock())

    def is_blocked(
        self,
        priority: FetchPriority | str,
        *,
        allow_high_priority: bool = True,
    ) -> bool:
        """Return whether a request at ``priority`` should be suppressed by backoff.

        ``live`` and ``user`` page fetches bypass periodic backoff when
        ``allow_high_priority=True``. Decorative asset batches such as logos pass
        ``allow_high_priority=False`` so they always yield during an active block.
        """
        normalized = normalize_priority(priority)
        if allow_high_priority and normalized in (PRIORITY_LIVE, PRIORITY_USER):
            return False
        return self.remaining_seconds() > 0.0

    def record_failure(self, *, retry_after: float | None = None) -> float:
        """Advance exponential backoff streak and return the applied cooldown seconds."""
        self._streak += 1
        exponent = min(self._streak - 1, 16)
        delay = min(self._max_seconds, self._base_seconds * (2**exponent))
        lo, hi = self._jitter
        if lo != hi:
            delay *= random.uniform(lo, hi)
        else:
            delay *= lo
        if retry_after is not None and retry_after > 0:
            delay = max(delay, min(float(retry_after), self._max_seconds))
        now = self._clock()
        self._until = max(self._until, now + delay)
        return max(0.0, self._until - now)

    def record_success(self) -> None:
        """Reset consecutive block streak and clear any active cooldown."""
        self._streak = 0
        self._until = 0.0


__all__ = [
    "PRIORITY_LIVE",
    "PRIORITY_RANK",
    "PRIORITY_SCAN",
    "PRIORITY_USER",
    "PRIORITY_WARM",
    "ChallengeBackoff",
    "FairPriorityGate",
    "FetchPriority",
    "RpmLimiter",
    "normalize_priority",
]
