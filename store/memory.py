"""Async-safe in-memory implementation.

Locks are held only for dictionary reads/writes - never across tool I/O - so
hundreds of concurrent requests queue only for microseconds. For multi-instance
Cloud Run deployments, implement the same three protocols with Firestore and
Redis; no agent or API code changes.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import Any

from ..audit import make_event
from ..models import AuditEvent, Run, utcnow
from .base import DedupeStore, IdempotencyStore, RunStore


class MemoryStore(RunStore, DedupeStore, IdempotencyStore):
    def __init__(self, *, max_idempotency_keys: int = 2000):
        self._lock = asyncio.Lock()
        self._runs: dict[str, dict[str, Run]] = {}
        self._audit: dict[str, list[AuditEvent]] = {}
        self._claims: set[str] = set()
        self._idem: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._max_idem = max_idempotency_keys

    @staticmethod
    def _key(tenant_id: str, run_id: str) -> str:
        return f"{tenant_id}:{run_id}"

    async def ping(self) -> bool:
        return True

    async def create(self, run: Run) -> None:
        async with self._lock:
            self._runs.setdefault(run.tenant_id, {})[run.id] = run.model_copy(deep=True)
            self._audit.setdefault(self._key(run.tenant_id, run.id), [])

    async def save(self, run: Run) -> None:
        async with self._lock:
            tenant_runs = self._runs.setdefault(run.tenant_id, {})
            run.updated_at = utcnow()
            tenant_runs[run.id] = run.model_copy(deep=True)

    async def get(self, tenant_id: str, run_id: str) -> Run | None:
        async with self._lock:
            run = self._runs.get(tenant_id, {}).get(run_id)
            return run.model_copy(deep=True) if run else None

    async def list(self, tenant_id: str, limit: int = 50) -> list[Run]:
        async with self._lock:
            runs = list(self._runs.get(tenant_id, {}).values())
            runs.sort(key=lambda r: r.created_at, reverse=True)
            return [r.model_copy(deep=True) for r in runs[:limit]]

    async def append_audit(
        self,
        *,
        tenant_id: str,
        run_id: str,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> AuditEvent:
        async with self._lock:
            chain = self._audit.setdefault(self._key(tenant_id, run_id), [])
            event = make_event(
                seq=len(chain) + 1,
                run_id=run_id,
                tenant_id=tenant_id,
                actor=actor,
                event_type=event_type,
                payload=payload,
                prev_hash=chain[-1].hash if chain else "0" * 64,
            )
            chain.append(event)
            return event.model_copy(deep=True)

    async def audit(self, tenant_id: str, run_id: str) -> list[AuditEvent]:
        async with self._lock:
            return [e.model_copy(deep=True) for e in self._audit.get(self._key(tenant_id, run_id), [])]

    async def claim(self, key: str) -> bool:
        async with self._lock:
            if key in self._claims:
                return False
            self._claims.add(key)
            return True

    async def get_idem(self, key: str) -> dict[str, Any] | None:
        async with self._lock:
            value = self._idem.get(key)
            return dict(value) if value else None

    async def set_idem(self, key: str, value: dict[str, Any]) -> None:
        async with self._lock:
            self._idem[key] = dict(value)
            self._idem.move_to_end(key)
            while len(self._idem) > self._max_idem:
                self._idem.popitem(last=False)

