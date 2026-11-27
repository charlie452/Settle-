"""Google Workspace adapters for the quinnjr/google-mcp tool gateway.

This gateway exposes Sheets, Drive, Gmail, Calendar and Docs over Streamable
HTTP at ``/mcp``. Settle maps its own ports onto those tools, so no agent code
changes when you switch from the offline demo to a real Google account.

Expected spreadsheet tabs (headers in row 1 are optional but recommended):

    Clients:    client_id | name | email | payment_score | reminders_sent |
                ignored_reminders | tags | timezone | suppressed | channel
    Invoices:   invoice_id | client_id | invoice_number | amount | currency |
                issued_at | due_at | status | paid_at | notes
    Payments:   invoice_id | amount | received_at | source
    SettleLog:  written automatically by Settle

Invoice PDFs in Drive are named like ``INV-1045_Orbit Media_3200_2026-05-30.pdf``.
The filename is parsed to recover an invoice when it is missing from the sheet.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..config import Settings
from ..models import Channel, ClientProfile, Invoice, PaymentSignal, ProposedAction
from .base import (
    CalendarPort,
    DedupePort,
    DrivePort,
    MailPort,
    Receipt,
    SheetPort,
    ToolBundle,
)
from .google import McpGateway


def _rows(result: Any) -> list[list[Any]]:
    values: Any = None
    if isinstance(result, dict):
        values = result.get("values")
        if values is None:
            for key in ("result", "data"):
                nested = result.get(key)
                if isinstance(nested, dict) and "values" in nested:
                    values = nested["values"]
                    break
    elif isinstance(result, list):
        values = result
    if not isinstance(values, list):
        return []
    return [list(row) if isinstance(row, list) else [row] for row in values]


def _data(rows: list[list[Any]], first_header: str) -> list[list[Any]]:
    if rows and str(rows[0][0] if rows[0] else "").strip().lower() == first_header.lower():
        return rows[1:]
    return rows


def _cell(row: list[Any], index: int) -> str:
    return str(row[index]).strip() if index < len(row) and row[index] is not None else ""


def _as_date(value: str, fallback: date) -> date:
    text = value.strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return fallback


def _as_float(value: str) -> float:
    cleaned = re.sub(r"[^0-9.\-]", "", value or "")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _as_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "y"}


class EmailResolver:
    """Maps Settle client ids to real email addresses, with a small cache."""

    def __init__(self, sheets: "WorkspaceSheets"):
        self.sheets = sheets
        self._cache: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def resolve(self, client_id: str) -> str:
        if "@" in client_id:
            return client_id
        async with self._lock:
            if client_id in self._cache:
                return self._cache[client_id]
            for profile in await self.sheets.list_clients():
                self._cache[profile.id] = profile.email
            return self._cache.get(client_id, client_id)


class WorkspaceSheets(SheetPort):
    def __init__(self, gateway: McpGateway, settings: Settings, dedupe: DedupePort):
        self.gateway = gateway
        self.dedupe = dedupe
        self.spreadsheet_id = settings.workspace_spreadsheet_id or ""
        self.clients_range = settings.workspace_clients_range
        self.invoices_range = settings.workspace_invoices_range
        self.payments_range = settings.workspace_payments_range
        self.log_range = settings.workspace_log_range
        self.audit_doc_id = settings.workspace_audit_doc_id

    async def _read(self, range_name: str) -> list[list[Any]]:
        if not self.spreadsheet_id:
            raise RuntimeError("SETTLE_WORKSPACE_SPREADSHEET_ID is not configured.")
        result = await self.gateway.call_tool(
            "sheets_read", {"spreadsheetId": self.spreadsheet_id, "range": range_name}
        )
        return _rows(result)

    async def list_invoices(self) -> list[Invoice]:
        today = date.today()
        invoices: list[Invoice] = []
        for row in _data(await self._read(self.invoices_range), "invoice_id"):
            issued = _as_date(_cell(row, 5), today - timedelta(days=30))
            due = _as_date(_cell(row, 6), today)
            paid_at_text = _cell(row, 8)
            invoices.append(
                Invoice(
                    id=_cell(row, 0) or f"inv-{_cell(row, 2)}",
                    client_id=_cell(row, 1),
                    number=_cell(row, 2),
                    amount=_as_float(_cell(row, 3)),
                    currency=_cell(row, 4) or "USD",
                    issued_at=issued,
                    due_at=due,
                    status=_cell(row, 7) or "unpaid",  # type: ignore[arg-type]
                    paid_at=_as_date(paid_at_text, due) if paid_at_text else None,
                    notes=_cell(row, 9) or None,
                )
            )
        return invoices

    async def list_clients(self) -> list[ClientProfile]:
        clients: list[ClientProfile] = []
        for row in _data(await self._read(self.clients_range), "client_id"):
            try:
                score = float(_cell(row, 3) or "0.8")
            except ValueError:
                score = 0.8
            channel = _cell(row, 9).lower()
            clients.append(
                ClientProfile(
                    id=_cell(row, 0),
                    name=_cell(row, 1) or _cell(row, 0),
                    email=_cell(row, 2),
                    payment_score=min(1.0, max(0.0, score)),
                    reminders_sent=int(_as_float(_cell(row, 4))),
                    ignored_reminders=int(_as_float(_cell(row, 5))),
                    tags=[t.strip() for t in _cell(row, 6).split(",") if t.strip()],
                    timezone=_cell(row, 7) or "UTC",
                    suppressed=_as_bool(_cell(row, 8)),
                    preferred_channel=Channel(channel) if channel in Channel._value2member_map_ else Channel.EMAIL,
                )
            )
        return [c for c in clients if c.id]

    async def list_payments(self) -> list[PaymentSignal]:
        today = date.today()
        payments: list[PaymentSignal] = []
        for row in _data(await self._read(self.payments_range), "invoice_id"):
            payments.append(
                PaymentSignal(
                    invoice_id=_cell(row, 0),
                    amount=_as_float(_cell(row, 1)),
                    received_at=_as_date(_cell(row, 2), today),
                    source=_cell(row, 3) or "sheet",
                )
            )
        return payments

    async def append_payment_log(self, action: ProposedAction) -> Receipt:
        if not await self.dedupe.claim(f"log:{action.idempotency_key}"):
            return Receipt(ok=True, detail="Log row already written.", duplicate_suppressed=True)
        result = await self.gateway.call_tool(
            "sheets_append",
            {
                "spreadsheetId": self.spreadsheet_id,
                "range": self.log_range,
                "values": [
                    [
                        datetime.now(timezone.utc).isoformat(),
                        action.invoice_id,
                        action.client_id,
                        action.kind.value,
                        action.amount,
                        action.idempotency_key,
                    ]
                ],
            },
        )
        ref = result.get("range") if isinstance(result, dict) else None
        if self.audit_doc_id:
            line = (
                f"{datetime.now(timezone.utc).isoformat()} | {action.client_name} | "
                f"{action.invoice_number} | {action.kind.value} | {action.currency} {action.amount:.2f}\n"
            )
            await self.gateway.call_tool(
                "docs_append_text", {"documentId": self.audit_doc_id, "text": line}
            )
        return Receipt(ok=True, external_ref=ref, detail="Logged to SettleLog and Google Doc.")


class WorkspaceDrive(DrivePort):
    def __init__(self, gateway: McpGateway, settings: Settings):
        self.gateway = gateway
        self.folder_id = settings.workspace_drive_folder_id

    async def search_invoice(self, client_id: str) -> Invoice | None:
        query = f"name contains '{client_id}' and mimeType = 'application/pdf'"
        if self.folder_id:
            query += f" and '{self.folder_id}' in parents"
        result = await self.gateway.call_tool(
            "drive_search", {"query": query, "pageSize": 10}
        )
        files = result.get("files", []) if isinstance(result, dict) else result
        if not isinstance(files, list) or not files:
            return None
        file = files[0]
        name = str(file.get("name", "")) if isinstance(file, dict) else str(file)
        number = ""
        amount = 0.0
        due = date.today() - timedelta(days=1)
        for token in re.split(r"[_\s.]+", name):
            if not number and re.fullmatch(r"INV-[A-Za-z0-9-]+", token, re.I):
                number = token.upper()
            if amount == 0.0:
                try:
                    amount = float(token.replace(",", ""))
                except ValueError:
                    pass
            try:
                due = date.fromisoformat(token[:10])
            except ValueError:
                pass
        if not number:
            return None
        return Invoice(
            id=f"inv-{number.lower()}",
            client_id=client_id,
            number=number,
            amount=amount,
            issued_at=due - timedelta(days=30),
            due_at=due,
            source="drive",
            recovered_from_drive=True,
            notes=f"Recovered from Drive file: {name}",
        )


class WorkspaceMail(MailPort):
    def __init__(self, gateway: McpGateway, dedupe: DedupePort, resolver: EmailResolver):
        self.gateway = gateway
        self.dedupe = dedupe
        self.resolver = resolver

    async def list_messages(self) -> list[dict]:
        result = await self.gateway.call_tool(
            "gmail_list_messages", {"maxResults": 100}
        )
        messages = result.get("messages", []) if isinstance(result, dict) else result
        return messages if isinstance(messages, list) else []

    async def send(self, action: ProposedAction, idempotency_key: str) -> Receipt:
        if not await self.dedupe.claim(f"mail:{idempotency_key}"):
            return Receipt(ok=True, detail="Duplicate suppressed.", duplicate_suppressed=True)
        to = action.recipient or await self.resolver.resolve(action.client_id)
        result = await self.gateway.call_tool(
            "gmail_send", {"to": to, "subject": action.subject, "body": action.body}
        )
        ref = result.get("id") if isinstance(result, dict) else None
        return Receipt(ok=True, external_ref=ref, detail=f"Email sent via Gmail to {to}.")

    async def verify(self, external_ref: str) -> Receipt:
        result = await self.gateway.call_tool(
            "gmail_get_message", {"messageId": external_ref}
        )
        ok = isinstance(result, dict) and bool(result.get("id"))
        return Receipt(ok=ok, detail="Delivery confirmed." if ok else "Message not found.")


class WorkspaceCalendar(CalendarPort):
    def __init__(
        self,
        gateway: McpGateway,
        dedupe: DedupePort,
        resolver: EmailResolver,
        calendar_id: str,
    ):
        self.gateway = gateway
        self.dedupe = dedupe
        self.resolver = resolver
        self.calendar_id = calendar_id

    async def book_call(self, action: ProposedAction, idempotency_key: str) -> Receipt:
        if not await self.dedupe.claim(f"calendar:{idempotency_key}"):
            return Receipt(ok=True, detail="Call already booked.", duplicate_suppressed=True)
        attendee = action.recipient or await self.resolver.resolve(action.client_id)
        start = action.send_after or datetime.now(timezone.utc) + timedelta(days=1)
        start = start.replace(hour=10, minute=0, second=0, microsecond=0)
        result = await self.gateway.call_tool(
            "calendar_create_event",
            {
                "calendarId": self.calendar_id,
                "summary": action.subject,
                "description": "15 minutes to resolve the overdue invoice.",
                "attendees": [attendee],
                "startDateTime": start.isoformat(),
                "endDateTime": (start + timedelta(minutes=15)).isoformat(),
                "sendUpdates": "none",
            },
        )
        ref = result.get("id") if isinstance(result, dict) else None
        return Receipt(ok=True, external_ref=ref, detail=f"Call booked with {attendee}.")

    async def verify(self, external_ref: str) -> Receipt:
        result = await self.gateway.call_tool(
            "calendar_get_event",
            {"calendarId": self.calendar_id, "eventId": external_ref},
        )
        ok = isinstance(result, dict) and bool(result.get("id"))
        return Receipt(ok=ok, detail="Event confirmed." if ok else "Event not found.")


def build_workspace_bundle(
    *, settings: Settings, dedupe: DedupePort
) -> tuple[ToolBundle, McpGateway]:
    import os

    gateway = McpGateway(
        os.environ["SETTLE_MCP_GATEWAY_URL"],
        os.environ.get("SETTLE_MCP_TOKEN"),
        audience=os.environ.get("SETTLE_MCP_AUDIENCE"),
    )
    sheets = WorkspaceSheets(gateway, settings, dedupe)
    resolver = EmailResolver(sheets)
    return (
        ToolBundle(
            mail=WorkspaceMail(gateway, dedupe, resolver),
            sheets=sheets,
            drive=WorkspaceDrive(gateway, settings),
            calendar=WorkspaceCalendar(gateway, dedupe, resolver, settings.workspace_calendar_id),
        ),
        gateway,
    )
