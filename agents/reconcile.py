"""Stage 2 - Reconcile invoices against incoming payment signals."""

from __future__ import annotations

from collections import defaultdict

from ..models import DiscoveryResult, ReconciliationResult
from .base import Agent, RunContext


class ReconcileAgent(Agent):
    name = "reconcile"

    async def run(self, ctx: RunContext) -> None:
        discovery = ctx.run.discovery or DiscoveryResult()
        received: dict[str, float] = defaultdict(float)
        for payment in discovery.payments:
            received[payment.invoice_id] += payment.amount

        paid_ids: list[str] = []
        outstanding: list[object] = []
        known_ids = {invoice.id for invoice in discovery.invoices}

        for invoice in discovery.invoices:
            total = received.get(invoice.id, 0.0)
            if invoice.status == "paid" or total >= invoice.amount * 0.98:
                paid_ids.append(invoice.id)
                continue
            updated = invoice.model_copy(
                update={"status": "partial" if total > 0 else invoice.status}
            )
            outstanding.append(updated)

        unmatched = [p for p in discovery.payments if p.invoice_id not in known_ids]
        recovered = [i for i in discovery.invoices if i.recovered_from_drive]

        ctx.run.reconciliation = ReconciliationResult(
            paid_invoice_ids=paid_ids,
            outstanding=outstanding,  # type: ignore[arg-type]
            recovered=recovered,
            unmatched_payments=unmatched,
            evidence={
                "matched_payments": sum(
                    1 for p in discovery.payments if p.invoice_id in known_ids
                ),
                "unmatched_payments": len(unmatched),
                "recovered_invoices": [i.id for i in recovered],
            },
        )
        await ctx.audit(
            self.name,
            "reconciliation.completed",
            {
                "paid": len(paid_ids),
                "outstanding": len(outstanding),
                "unmatched_payments": len(unmatched),
                "recovered": len(recovered),
            },
        )
