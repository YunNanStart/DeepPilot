"""Deterministic multi-resource locking for FastLane (sorted keys + asyncio FIFO locks)."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import Iterable

ResourceKey = tuple


class LockAcquireTimeout(TimeoutError):
    pass


class ResourceLocks:
    def __init__(self) -> None:
        self._locks: dict[ResourceKey, asyncio.Lock] = {}

    def _lock_for(self, key: ResourceKey) -> asyncio.Lock:
        lk = self._locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[key] = lk
        return lk

    def held_keys(self) -> list[ResourceKey]:
        return [k for k, lk in self._locks.items() if lk.locked()]

    def is_held(self, key: ResourceKey) -> bool:
        lk = self._locks.get(tuple(key))
        return bool(lk and lk.locked())

    @asynccontextmanager
    async def hold(self, keys: Iterable[ResourceKey], timeout: float = 5.0):
        klist = sorted({tuple(k) for k in keys})
        if not klist:
            yield
            return
        deadline = time.monotonic() + max(0.05, timeout)
        acquired: list[asyncio.Lock] = []
        try:
            for k in klist:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise LockAcquireTimeout(f"timed out acquiring resource lock {k}")
                lk = self._lock_for(k)
                try:
                    async with asyncio.timeout(left):
                        await lk.acquire()
                except (asyncio.TimeoutError, TimeoutError) as exc:
                    raise LockAcquireTimeout(f"timed out acquiring resource lock {k}") from exc
                acquired.append(lk)
            yield
        finally:
            for lk in reversed(acquired):
                lk.release()
