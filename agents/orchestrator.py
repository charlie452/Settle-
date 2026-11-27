"""Coordinates the five agents with per-run isolation and bounded concurrency.

Design notes for scale:
- No global lock covers tool I/O. Locks are per run and only serialize
  plan/approve transitions for that same run.
- Every stage has a timeout, so one slow provider cannot hang a request.
- Actions are executed concurrently but through a semaphore, so a burst of
  200 users cannot open 200 simultaneous provider calls per instance.
"""

from __future__ import annotations

import asyncio
import time

from ..clock import Clock, SystemClock
from ..config import Settings
from ..errors import ConflictError, NotFoundError, ValidationError
from ..metrics import Metrics
from ..models import ActionStatus, Run, RunStatus
from ..policy import PolicyConfig
from ..reporting import build_report_entries
from ..store.base import RunStore
from ..tools.base import ToolBundle
from .act import ActAgent
from .base import RunContext
from .decide import DecideAgent
from .discover import DiscoverAgent
from .reconcile import ReconcileAgent
from .verify import VerifyAgent


class Orchestrator:
    def __init__(
        self,
        *,
        settings: Settings,
        store: RunStore,
        metrics: Metrics,
        clock: Clock | None = None,
    ):
        self.settings = settings
        self.store = store
        self.metrics = metrics
        self.clock = clock or SystemClock()
        self.policy = PolicyConfig.from_settings(settings)
        self._discover = DiscoverAgent()
        self._reconcile = ReconcileAgent()
        self._decide = DecideAgent()
        self._act = ActAgent()
        self._verify = VerifyAgent()
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def _lock_for(self, tenant_id: str, run_id: str) -> asyncio.Lock:
        key = f"{tenant_id}:{run_id}"
        async with self._locks_guard:
            return self._locks.setdefault(key, asyncio.Lock())

    def _context(self, run: Run, tools: ToolBundle) -> RunContext:
        return RunContext(
            run=run,
            tools=tools,
            store=self.store,
            settings=self.settings,
            policy=self.policy,
            clock=self.clock,
        )

    async def plan(self, run: Run, tools: ToolBundle) -> Run:
        run.status = RunStatus.PLANNING
        await self.store.save(run)
        async with await self._lock_for(run.tenant_id, run.id):
            ctx = self._context(run, tools)
            started = time.perf_counter()
            try:
                for agent in (self._discover, self._reconcile, self._decide):
                    await asyncio.wait_for(
                        agent.run(ctx), timeout=self.settings.stage_timeout_seconds
                    )
            except asyncio.TimeoutError as exc:
                run.status = RunStatus.FAILED
                run.error = f"Stage timed out after {self.settings.stage_timeout_seconds}s"
                await self.store.save(run)
                await ctx.audit(self._discover.name, "run.failed", {"error": run.error})
                raise RuntimeError(run.error) from exc

            run.status = RunStatus.AWAITING_APPROVAL
            await self.store.save(run)
            await ctx.audit(
                "orchestrator",
                "run.planned",
                {
                    "actions": len(run.plan),
                    "summary": run.summary,
                    "requires_approval": True,
                },
            )

        await self.metrics.incr_many(
            {
                "plans_generated": 1,
                "actions_proposed": len(run.plan),
            }
        )
        await self.metrics.record_latency_ms((time.perf_counter() - started) * 1000)
        return await self.store.get(run.tenant_id, run.id) or run

    async def approve(
        self,
        *,
        tenant_id: str,
        run_id: str,
        action_ids: list[str],
        approver: str,
        tools: ToolBundle,
        note: str | None = None,
    ) -> Run:
        async with await self._lock_for(tenant_id, run_id):
            run = await self.store.get(tenant_id, run_id)
            if run is None:
                raise NotFoundError("Run not found.")
            if run.status is not RunStatus.AWAITING_APPROVAL:
                raise ConflictError(
                    f"Run is '{run.status.value}', not 'awaiting_approval'. Cannot approve twice."
                )

            requested = set(action_ids)
            available = {a.id for a in run.plan}
            unknown = requested - available
            if unknown:
                raise ValidationError(f"Unknown action ids: {sorted(unknown)}")
            if not requested:
                raise ValidationError("Approve at least one action, or cancel the run.")

            ctx = self._context(run, tools)
            await ctx.audit(
                "human",
                "approval.granted",
                {
                    "approver": approver,
                    "action_ids": sorted(requested),
                    "note": note,
                },
            )
            for action in run.plan:
                if action.id in requested:
                    action.approved = True

            run.status = RunStatus.EXECUTING
            await self.store.save(run)

            try:
                results = await asyncio.wait_for(
                    self._act.execute_approved(ctx, requested),
                    timeout=self.settings.stage_timeout_seconds,
                )
                results = await asyncio.wait_for(
                    self._verify.verify_execution(ctx, results, requested),
                    timeout=self.settings.stage_timeout_seconds,
                )
            except asyncio.TimeoutError as exc:
                run.status = RunStatus.FAILED
                run.error = "Execution stage timed out."
                await self.store.save(run)
                await ctx.audit("orchestrator", "run.failed", {"error": run.error})
                raise RuntimeError(run.error) from exc

            run.results = results

            if tools.docs is not None:
                entries = build_report_entries(run)
                receipt = await tools.docs.append_report(
                    entries,
                    f"{run.tenant_id}:{run.id}",
                    doc_id=run.audit_doc_id,
                )
                run.doc_report_status = (
                    "already-written" if receipt.duplicate_suppressed else "written" if receipt.ok else "failed"
                )
                run.doc_report_ref = receipt.external_ref
                await ctx.audit(
                    "orchestrator",
                    "report.written" if receipt.ok else "report.failed",
                    {
                        "rows": len(entries),
                        "doc": receipt.external_ref,
                        "detail": receipt.detail,
                    },
                )

            run.status = RunStatus.COMPLETED
            await self.store.save(run)
            await ctx.audit(
                "orchestrator",
                "run.completed",
                {
                    "sent": sum(1 for r in results if r.status is ActionStatus.SENT),
                    "failed": sum(1 for r in results if r.status is ActionStatus.FAILED),
                },
            )

        await self.metrics.incr_many(
            {
                "actions_approved": len(requested),
                "actions_sent": sum(1 for r in results if r.status is ActionStatus.SENT),
                "actions_failed": sum(1 for r in results if r.status is ActionStatus.FAILED),
                "duplicates_suppressed": sum(
                    1 for r in results if r.duplicate_suppressed
                ),
            }
        )
        return await self.store.get(tenant_id, run_id) or run  # type: ignore[return-value]

    async def cancel(self, *, tenant_id: str, run_id: str, actor: str) -> Run:
        async with await self._lock_for(tenant_id, run_id):
            run = await self.store.get(tenant_id, run_id)
            if run is None:
                raise NotFoundError("Run not found.")
            if run.status not in (
                RunStatus.PLANNING,
                RunStatus.AWAITING_APPROVAL,
            ):
                raise ConflictError("Only planned runs can be cancelled.")
            run.status = RunStatus.CANCELLED
            await self.store.save(run)
            await self.store.append_audit(
                tenant_id=tenant_id,
                run_id=run_id,
                actor=actor,
                event_type="run.cancelled",
                payload={},
            )
            return run
