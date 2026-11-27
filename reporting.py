"""Build plain-English payment status rows for the Google Doc report."""

from __future__ import annotations

from .models import ActionStatus, Run


def _money(amount: float, currency: str) -> str:
    try:
        return f"{currency} {amount:,.2f}"
    except Exception:
        return f"{currency} {amount}"


def _paid_amount(run: Run, invoice_id: str) -> float:
    discovery = run.discovery
    if discovery is None:
        return 0.0
    return sum(
        signal.amount
        for signal in discovery.payments
        if signal.invoice_id == invoice_id
    )


def build_report_entries(run: Run) -> list[dict]:
    """One row per invoice: paid, half paid, pending, and what happens next."""

    result_by_action = {result.action_id: result for result in run.results}
    action_by_invoice = {action.invoice_id: action for action in run.plan}
    recon = run.reconciliation
    paid_ids = set(recon.paid_invoice_ids) if recon else set()
    outstanding_ids = {invoice.id for invoice in (recon.outstanding if recon else [])}

    invoices: dict[str, object] = {}
    if run.discovery:
        for invoice in run.discovery.invoices:
            invoices[invoice.id] = invoice
    if recon:
        for invoice in recon.recovered:
            invoices[invoice.id] = invoice
        for invoice in recon.outstanding:
            invoices[invoice.id] = invoice

    client_names: dict[str, str] = {}
    if run.discovery:
        client_names = {cid: client.name for cid, client in run.discovery.clients.items()}
    for action in run.plan:
        client_names.setdefault(action.client_id, action.client_name)

    entries: list[dict] = []
    seen: set[str] = set()
    for invoice_id, invoice in invoices.items():
        seen.add(invoice_id)
        client_id = getattr(invoice, "client_id", "unknown")
        client_name = client_names.get(client_id, "Client")
        number = getattr(invoice, "number", invoice_id)
        amount = float(getattr(invoice, "amount", 0.0) or 0.0)
        currency = getattr(invoice, "currency", "USD") or "USD"
        paid_amount = _paid_amount(run, invoice_id)

        status = invoice.status if hasattr(invoice, "status") else "unpaid"
        if invoice_id in paid_ids or status == "paid":
            label = "Paid"
            next_step = "Send a thank-you note. No chasing needed."
        elif status == "partial" or (0 < paid_amount < amount):
            label = "Half paid"
            next_step = "Confirm the balance and ask when the remainder will clear."
        elif invoice_id in outstanding_ids or status == "unpaid":
            label = "Payment pending"
            next_step = "Send a friendly reminder and watch for the payment."
        else:
            label = "Needs review"
            next_step = "Check the invoice record before contacting the client."

        action = action_by_invoice.get(invoice_id)
        if action:
            result = result_by_action.get(action.id)
            if result and result.status is ActionStatus.SENT:
                if "Gmail draft" in result.detail or "Draft saved" in result.detail:
                    next_step += " A Gmail draft is ready for you to review and send."
                else:
                    next_step += " Follow-up was sent and verified."
            elif result and result.status is ActionStatus.FAILED:
                next_step += " The follow-up failed; check the audit proof."
            elif action.kind.value == "schedule_call":
                next_step = "Book a call and send a short status report to this client."
            elif action.kind.value == "firm_reminder":
                next_step = "Send a firm reminder with a clear payment deadline."
            elif action.kind.value == "nudge":
                next_step = "Send a friendly nudge; the client usually pays on time."

        entries.append(
            {
                "client": client_name,
                "invoice": number,
                "amount": _money(amount, currency),
                "status": label,
                "next_step": next_step,
                "paid_amount": _money(paid_amount, currency) if paid_amount else None,
            }
        )

    seen.update(paid_ids)
    for invoice_id in paid_ids - seen:
        entries.append(
            {
                "client": client_names.get("unknown", "Client"),
                "invoice": invoice_id,
                "amount": "—",
                "status": "Paid",
                "next_step": "Send a thank-you note. No chasing needed.",
                "paid_amount": None,
            }
        )

    entries.sort(key=lambda row: (row["status"] != "Payment pending", row["client"]))
    return entries
