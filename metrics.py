"""Small, dependency-free observability layer.

Exposes the numbers an evaluator actually cares about: how often the agent was
allowed to act, how many duplicate sends it prevented, and its p95 planning
latency under load.
"""

from __future__ import annotations

import asyncio
from collections import deque

from .models import MetricSnapshot


class Metrics:
    def __init__(self, *, window: int = 1000):
        self._lock = asyncio.Lock()
        self._counts: dict[str, int] = {}
        self._latencies: deque[float] = deque(maxlen=window)

    async def incr(self, name: str, amount: int = 1) -> None:
        async with self._lock:
            self._counts[name] = self._counts.get(name, 0) + amount

    async def incr_many(self, values: dict[str, int]) -> None:
        async with self._lock:
            for name, amount in values.items():
                self._counts[name] = self._counts.get(name, 0) + amount

    async def record_latency_ms(self, value: float) -> None:
        async with self._lock:
            self._latencies.append(value)

    async def snapshot(self) -> MetricSnapshot:
        async with self._lock:
            counts = dict(self._counts)
            latencies = sorted(self._latencies)
        p95 = 0.0
        if latencies:
            index = min(len(latencies) - 1, int(len(latencies) * 0.95))
            p95 = round(latencies[index], 2)
        return MetricSnapshot(
            runs_created=counts.get("runs_created", 0),
            plans_generated=counts.get("plans_generated", 0),
            actions_proposed=counts.get("actions_proposed", 0),
            actions_approved=counts.get("actions_approved", 0),
            actions_sent=counts.get("actions_sent", 0),
            actions_failed=counts.get("actions_failed", 0),
            duplicates_suppressed=counts.get("duplicates_suppressed", 0),
            approvals_rejected=counts.get("approvals_rejected", 0),
            rate_limit_rejections=counts.get("rate_limit_rejections", 0),
            plan_p95_ms=p95,
        )
