"""Turn a plain-English instruction into one safe Google Sheets edit.

Only a small, explicit set of commands is accepted. The caller's text is
treated as data; it is never executed and never widens what can be changed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

INVOICE_RE = re.compile(r"\bINV[-\s#]*([A-Z0-9]+)\b", re.IGNORECASE)
DATE_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b"
)


@dataclass(frozen=True)
class SheetEdit:
    invoice: str
    column: str
    value: str
    spoken: str


def parse_sheet_edit(text: str) -> SheetEdit | None:
    """Return an edit if the message is a recognised Sheet instruction."""

    raw = (text or "").strip()
    lower = raw.lower()
    invoice_match = INVOICE_RE.search(raw)
    if invoice_match is None:
        return None
    invoice = f"INV-{invoice_match.group(1).upper()}"

    # Status changes: "mark INV-1042 as paid", "INV-1042 is half paid".
    status_aliases = (
        ("half paid", "Half paid"),
        ("half-paid", "Half paid"),
        ("partially paid", "Half paid"),
        ("payment pending", "Payment pending"),
        ("pending", "Payment pending"),
        ("unpaid", "Payment pending"),
        ("paid", "Paid"),
        ("needs review", "Needs review"),
    )
    if any(word in lower for word in ("mark", "set status", "status", "mark as", "is paid", "has paid", "paid")):
        for phrase, label in status_aliases:
            if phrase in lower:
                return SheetEdit(invoice, "Status", label, f"marked {invoice} as {label.lower()}")

    if "due" in lower:
        date_match = DATE_RE.search(raw)
        if date_match:
            return SheetEdit(
                invoice, "Due date", date_match.group(1),
                f"set the due date for {invoice} to {date_match.group(1)}",
            )

    if "invoice date" in lower or "issued" in lower:
        date_match = DATE_RE.search(raw)
        if date_match:
            return SheetEdit(
                invoice, "Invoice date", date_match.group(1),
                f"set the invoice date for {invoice} to {date_match.group(1)}",
            )

    if "amount" in lower:
        amount_match = re.search(r"(?:USD|\$|£|€)?\s?([\d,]+(?:\.\d{2})?)", raw)
        if amount_match:
            return SheetEdit(
                invoice, "Amount", amount_match.group(1),
                f"set the amount for {invoice} to {amount_match.group(1)}",
            )

    if "next step" in lower or "follow up" in lower or "follow-up" in lower:
        marker = re.search(r"(?:to|=|as|:)\s*(.+)$", raw, re.IGNORECASE)
        if marker:
            value = marker.group(1).strip().strip('"\'')[:200]
            if value:
                return SheetEdit(invoice, "Next step", value, f"changed the next step for {invoice}")

    return None
