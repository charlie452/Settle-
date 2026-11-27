"""Stage 5 - Confirm effects and enforce the approval boundary."""

from __future__ import annotations

import asyncio

from ..models import ActionResult, ActionStatus, Channel
from .base import Agent, RunContext


class VerifyAgent(Agent):
    name = "verify"

    async def run(self, ctx: RunContext) -> None:
        raise RuntimeError("Use verify_execution() - verification follows execution.")

    async def verify_execution(
        self, ctx: RunContext, results: list[ActionResult], approved_ids: set[str]
    ) -> list[ActionResult]:
        actions = {a.id: a for a in ctx.run.plan}

        # Safety invariant: nothing may be executed that was not explicitly approved.
        violations = [r.action_id for r in results if r.action_id not in approved_ids]
        if violations:
            await ctx.audit(
                self.name, "approval.violation", {"action_ids": violations}
            )
            for result in results:
                if result.action_id in violations:
                    result.status = ActionStatus.FAILED
                    result.detail = "Executed without approval."

        async def confirm(result: ActionResult) -> None:
            if result.status is not ActionStatus.SENT or not result.external_ref:
                return
            action = actions[result.action_id]
            try:
                if action.channel is Channel.CALENDAR:
                    receipt = await ctx.tools.calendar.verify(result.external_ref)
                else:
                    receipt = await ctx.tools.mail.verify(result.external_ref)
                if receipt.ok:
                    result.detail += "; verified"
                else:
                    result.status = ActionStatus.FAILED
                    result.detail = "Delivery verification failed."
            except Exception as exc:
                result.status = ActionStatus.FAILED
                result.detail = f"Verification error: {exc}"

        await asyncio.gather(*(confirm(r) for r in results))

        verified = sum(1 for r in results if r.status is ActionStatus.SENT)
        await ctx.audit(
            self.name,
            "verification.completed",
            {
                "verified": verified,
                "failed": sum(1 for r in results if r.status is ActionStatus.FAILED),
                "approvals_checked": len(approved_ids),
                "violations": violations,
            },
        )
        return results
