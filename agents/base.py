"""Shared agent context and protocol."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from ..clock import Clock
from ..config import Settings
from ..models import Run
from ..policy import PolicyConfig
from ..store.base import RunStore
from ..tools.base import ToolBundle


@dataclass
class RunContext:
    run: Run
    tools: ToolBundle
    store: RunStore
    settings: Settings
    policy: PolicyConfig
    clock: Clock

    async def audit(
        self, actor: str, event_type: str, payload: dict[str, Any] | None = None
    ) -> None:
        await self.store.append_audit(
            tenant_id=self.run.tenant_id,
            run_id=self.run.id,
            actor=actor,
            event_type=event_type,
            payload=payload,
        )


class Agent(ABC):
    name: str = "agent"

    @abstractmethod
    async def run(self, ctx: RunContext) -> None:
        """Mutate ``ctx.run`` and write audit events."""
