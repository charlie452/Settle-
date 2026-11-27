"""Stage 1 - Discover invoices, clients and payment signals."""

from __future__ import annotations

import asyncio

from ..models import DiscoveryResult
from .base import Agent, RunContext


class DiscoverAgent(Agent):
    name = "discover"

    async def run(self, ctx: RunContext) -> None:
        clients_result, invoices_result, payments_result = await asyncio.gather(
            ctx.tools.sheets.list_clients(),
            ctx.tools.sheets.list_invoices(),
            ctx.tools.sheets.list_payments(),
            return_exceptions=True,
        )

        errors: list[str] = []
        clients = [] if isinstance(clients_result, Exception) else clients_result
        invoices = [] if isinstance(invoices_result, Exception) else invoices_result
        payments = [] if isinstance(payments_result, Exception) else payments_result

        for label, result in (
            ("clients", clients_result),
            ("invoices", invoices_result),
            ("payments", payments_result),
        ):
            if isinstance(result, Exception):
                errors.append(f"{label}: {result}")

        client_map = {c.id: c for c in clients}
        if ctx.run.client_filter:
            wanted = set(ctx.run.client_filter)
            client_map = {k: v for k, v in client_map.items() if k in wanted}
            invoices = [i for i in invoices if i.client_id in wanted]

        # Failure handling that makes the agent useful in messy real inboxes:
        # if a client has no invoice in the sheet, look for the PDF in Drive.
        missing = [cid for cid in client_map if not any(i.client_id == cid for i in invoices)]
        if missing:
            semaphore = asyncio.Semaphore(ctx.settings.max_concurrent_actions)

            async def recover(client_id: str):
                async with semaphore:
                    return client_id, await ctx.tools.drive.search_invoice(client_id)

            recovered_results = await asyncio.gather(
                *(recover(cid) for cid in missing), return_exceptions=True
            )
            for item in recovered_results:
                if isinstance(item, Exception):
                    errors.append(f"drive: {item}")
                    continue
                cid, invoice = item
                if invoice is not None:
                    invoices.append(invoice)
                    await ctx.audit(
                        self.name,
                        "invoice.recovered",
                        {"client_id": cid, "invoice_id": invoice.id, "source": "drive"},
                    )

        ctx.run.discovery = DiscoveryResult(
            invoices=invoices,
            clients=client_map,
            payments=payments,
            errors=errors,
        )
        await ctx.audit(
            self.name,
            "discovery.completed",
            {
                "clients": len(client_map),
                "invoices": len(invoices),
                "payment_signals": len(payments),
                "errors": errors,
            },
        )
