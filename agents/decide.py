"""Stage 3 - Turn outstanding invoices into individually justified actions."""

from __future__ import annotations

from collections import Counter

from ..models import (
    ActionKind,
    DiscoveryResult,
    ProposedAction,
    ReconciliationResult,
)
from ..policy import decide, draft_message
from ..tools.google import enrich_rationale
from .base import Agent, RunContext


class DecideAgent(Agent):
    name = "decide"

    async def run(self, ctx: RunContext) -> None:
        discovery = ctx.run.discovery or DiscoveryResult()
        reconciliation = ctx.run.reconciliation or ReconciliationResult()
        now = ctx.clock.now()
        actions: list[ProposedAction] = []

        for invoice in reconciliation.outstanding:
            client = discovery.clients.get(invoice.client_id)
            if client is None:
                continue
            decision = decide(invoice, client, now=now, config=ctx.policy)
            if decision.kind is ActionKind.NONE:
                continue

            rationale = list(decision.rationale)
            if ctx.settings.gemini_api_key:
                enriched = await enrich_rationale(
                    " ".join(rationale),
                    ctx.settings.gemini_api_key,
                    ctx.settings.gemini_model,
                )
                if enriched:
                    rationale.append(f"Gemini: {enriched}")

            subject, body = draft_message(decision, invoice, client, now=now)
            action_id = f"act-{invoice.id}"
            actions.append(
                ProposedAction(
                    id=action_id,
                    run_id=ctx.run.id,
                    client_id=client.id,
                    client_name=client.name,
                    invoice_id=invoice.id,
                    invoice_number=invoice.number,
                    recipient=client.email,
                    amount=invoice.amount,
                    currency=invoice.currency,
                    kind=decision.kind,
                    channel=decision.channel,
                    subject=subject,
                    body=body,
                    rationale=rationale,
                    evidence=decision.evidence,
                    risk=decision.risk,
                    send_after=decision.send_after,
                    idempotency_key=f"{ctx.run.tenant_id}:{ctx.run.id}:{action_id}",
                )
            )
            await ctx.audit(
                self.name,
                "decision.made",
                {
                    "action_id": action_id,
                    "client_id": client.id,
                    "kind": decision.kind.value,
                    "risk": decision.risk.value,
                    "rationale": rationale,
                },
            )

        ctx.run.plan = actions
        counts = Counter(a.kind.value for a in actions)
        recovered = sum(1 for a in actions if a.evidence.get("recovered_from_drive"))
        parts = [f"{count} {kind}" for kind, count in sorted(counts.items())]
        ctx.run.summary = (
            f"{len(actions)} action(s) proposed"
            + (f" ({', '.join(parts)})" if parts else "")
            + (f"; {recovered} invoice(s) recovered from Drive" if recovered else "")
            + f"; {len(reconciliation.paid_invoice_ids)} already paid."
        )
        await ctx.audit(
            self.name, "plan.completed", {"actions": len(actions), "summary": ctx.run.summary}
        )
