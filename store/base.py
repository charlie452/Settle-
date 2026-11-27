"""Storage contracts used by the orchestrator and the HTTP layer."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..models import AuditEvent, Run


class RunStore(ABC):
    @abstractmethod
    async def ping(self) -> bool: ...

    @abstractmethod
    async def create(self, run: Run) -> None: ...

    @abstractmethod
    async def save(self, run: Run) -> None: ...

    @abstractmethod
    async def get(self, tenant_id: str, run_id: str) -> Run | None: ...

    @abstractmethod
    async def list(self, tenant_id: str, limit: int = 50) -> list[Run]: ...

    @abstractmethod
    async def append_audit(
        self,
        *,
        tenant_id: str,
        run_id: str,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> AuditEvent: ...

    @abstractmethod
    async def audit(self, tenant_id: str, run_id: str) -> list[AuditEvent]: ...


class DedupeStore(ABC):
    @abstractmethod
    async def claim(self, key: str) -> bool: ...


class IdempotencyStore(ABC):
    @abstractmethod
    async def get_idem(self, key: str) -> dict[str, Any] | None: ...

    @abstractmethod
    async def set_idem(self, key: str, value: dict[str, Any]) -> None: ...
