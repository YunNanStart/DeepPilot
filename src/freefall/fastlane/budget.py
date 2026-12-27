"""Budget and concurrency guardrails for local-relay Flash model requests."""
from __future__ import annotations

import asyncio
import time
from collections import deque

from .config import FastLaneConfig


class BudgetLedger:
    def __init__(self, cfg: FastLaneConfig, max_in_flight: int | None = None) -> None:
        self.cfg = cfg
        self.sem = asyncio.Semaphore(max_in_flight if max_in_flight is not None else cfg.max_concurrent_vlm)
        self._session_events: deque[tuple[float, float]] = deque()
        self._task_spent: dict[int, float] = {}
        self._main_times: dict[int, deque[float]] = {}
        self._spec_times: dict[int, deque[float]] = {}
        self.total_requests = 0
        self.total_credit = 0.0

    def _prune(self, now: float) -> None:
        while self._session_events and now - self._session_events[0][0] > 3600.0:
            self._session_events.popleft()
        cutoff = now - 60.0
        for d in (self._main_times, self._spec_times):
            for dq in d.values():
                while dq and dq[0] < cutoff:
                    dq.popleft()

    def can_start_task_request(self, task_id: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        self._prune(now)
        session_credit = sum(c for _, c in self._session_events)
        if self.cfg.session_credit_limit > 0 and session_credit >= self.cfg.session_credit_limit:
            return False
        if self.cfg.task_credit_limit > 0 and self._task_spent.get(task_id, 0.0) >= self.cfg.task_credit_limit:
            return False
        return True

    def can_start_speculative(self, task_id: int, now: float | None = None) -> bool:
        if not self.cfg.speculative_enabled:
            return False
        now = time.monotonic() if now is None else now
        self._prune(now)
        if not self.can_start_task_request(task_id, now):
            return False
        spec_n = len(self._spec_times.get(task_id, ()))
        # Allow first speculative launch on a brand-new task from partial speech (true act-while-speaking),
        # while bounding total speculative launches per task per minute to avoid self-congestion.
        return spec_n < 4

    async def acquire_slot(self, timeout: float = 5.0) -> bool:
        try:
            async with asyncio.timeout(timeout):
                await self.sem.acquire()
            return True
        except (asyncio.TimeoutError, TimeoutError):
            return False

    def release_slot(self) -> None:
        self.sem.release()

    def record_usage(self, task_id: int, credit: float | None, *, is_speculative: bool = False, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        c = float(credit) if isinstance(credit, (int, float)) and credit >= 0 else 0.01
        self._session_events.append((now, c))
        self._task_spent[task_id] = self._task_spent.get(task_id, 0.0) + c
        self.total_credit += c
        self.total_requests += 1
        if is_speculative:
            self._spec_times.setdefault(task_id, deque()).append(now)
        else:
            self._main_times.setdefault(task_id, deque()).append(now)

    def note_main_launch(self, task_id: int, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._main_times.setdefault(task_id, deque()).append(now)

    def note_speculative_launch(self, task_id: int, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._spec_times.setdefault(task_id, deque()).append(now)
