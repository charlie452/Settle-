"""Stage 4 - Execute only the actions a human approved."""

from __future__ import annotations

import asyncio

from ..models import ActionResult, ActionStatus, Channel, ProposedAction
from .base import Agent, RunContext


class ActAgent(Agent):
    name = "act"

    async def run(self, ctx: RunContext) -> None:
        raise RuntimeError("Use execute_approved() - actions require approval.")

    async def execute_approved(
        self, ctx: RunContext, approved_ids: set[str]
    ) -> list[ActionResult]:
        approved = [a for a in ctx.run.plan if a.id in approved_ids]
        semaphore = asyncio.Semaphore(ctx.settings.max_concurrent_actions)

        async def execute(action: ProposedAction) -> ActionResult:
            async with semaphore:
                try:
                    if action.channel is Channel.CALENDAR:
                        receipt = await ctx.tools.calendar.book_call(
                            action, action.idempotency_key
                        )
                    else:
                        receipt = await ctx.tools.mail.send(action, action.idempotency_key)

                    if not receipt.ok:
                        result = ActionResult(
                            action_id=action.id,
                            client_id=action.client_id,
                            status=ActionStatus.FAILED,
                            detail=receipt.detail,
                            external_ref=receipt.external_ref,
                        )
                    else:
                        await ctx.tools.sheets.append_payment_log(action)
                        result = ActionResult(
                            action_id=action.id,
                            client_id=action.client_id,
                            status=ActionStatus.SENT,
                            detail=receipt.detail,
                            external_ref=receipt.external_ref,
                            duplicate_suppressed=receipt.duplicate_suppressed,
                        )
                except Exception as exc:  # one bad client must not fail the run
                    result = ActionResult(
                        action_id=action.id,
                        client_id=action.client_id,
                        status=ActionStatus.FAILED,
                        detail=f"{type(exc).__name__}: {exc}",
                    )

                await ctx.audit(
                    self.name,
                    "action.executed",
                    {
                        "action_id": action.id,
                        "client_id": action.client_id,
                        "status": result.status.value,
                        "external_ref": result.external_ref,
                        "duplicate_suppressed": result.duplicate_suppressed,
                    },
                )
                return result

        results = await asyncio.gather(*(execute(a) for a in approved))
        return sorted(results, key=lambda r: r.action_id)
