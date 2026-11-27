"""Deterministic in-memory tools.

They behave like the real Gmail / Sheets / Drive / Calendar adapters (including
idempotency and latency) but need no credentials, which makes the agentathon
demo and the evaluation harness reproducible.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger("settle.mock")

from ..models import (
    ClientProfile,
    Invoice,
    PaymentSignal,
    ProposedAction,
)
from .base import Receipt, ToolBundle


class MockMail:
    def __init__(self, bundle: "MockToolBundle"):
        self.bundle = bundle

    async def list_messages(self) -> list[dict]:
        await self.bundle._tick()
        async with self.bundle.lock:
            return [dict(m) for m in self.bundle.messages]

    async def send(self, action: ProposedAction, idempotency_key: str) -> Receipt:
        await self.bundle._tick()
        async with self.bundle.lock:
            if idempotency_key in self.bundle.sent_messages:
                return Receipt(
                    ok=True,
                    external_ref=self.bundle.sent_messages[idempotency_key]["ref"],
                    detail="Duplicate suppressed by idempotency key.",
                    duplicate_suppressed=True,
                )
            ref = f"msg_{uuid4().hex[:12]}"
            self.bundle.sent_messages[idempotency_key] = {
                "ref": ref,
                "client_id": action.client_id,
                "subject": action.subject,
                "body": action.body,
            }
            return Receipt(ok=True, external_ref=ref, detail="Email queued.")

    async def verify(self, external_ref: str) -> Receipt:
        async with self.bundle.lock:
            found = any(m["ref"] == external_ref for m in self.bundle.sent_messages.values())
        return Receipt(ok=found, detail="Delivery confirmed." if found else "Message not found.")


class MockSheets:
    def __init__(self, bundle: "MockToolBundle"):
        self.bundle = bundle

    async def list_invoices(self) -> list[Invoice]:
        await self.bundle._tick()
        async with self.bundle.lock:
            return [inv.model_copy(deep=True) for inv in self.bundle.invoices]

    async def list_clients(self) -> list[ClientProfile]:
        await self.bundle._tick()
        async with self.bundle.lock:
            return [c.model_copy(deep=True) for c in self.bundle.clients.values()]

    async def list_payments(self) -> list[PaymentSignal]:
        await self.bundle._tick()
        async with self.bundle.lock:
            return [p.model_copy(deep=True) for p in self.bundle.payments]

    async def append_payment_log(self, action: ProposedAction) -> Receipt:
        await self.bundle._tick()
        async with self.bundle.lock:
            row = {
                "invoice_id": action.invoice_id,
                "client_id": action.client_id,
                "action": action.kind.value,
                "amount": action.amount,
                "idempotency_key": action.idempotency_key,
            }
            if row["idempotency_key"] in self.bundle.log_keys:
                return Receipt(ok=True, detail="Log row already written.", duplicate_suppressed=True)
            self.bundle.log_keys.add(action.idempotency_key)
            self.bundle.payment_log.append(row)
            return Receipt(ok=True, external_ref=f"row_{len(self.bundle.payment_log)}", detail="Logged.")


class MockDrive:
    def __init__(self, bundle: "MockToolBundle"):
        self.bundle = bundle

    async def search_invoice(self, client_id: str) -> Invoice | None:
        await self.bundle._tick()
        async with self.bundle.lock:
            for inv in self.bundle.drive_docs:
                if inv.client_id == client_id:
                    recovered = inv.model_copy(deep=True)
                    recovered.source = "drive"
                    recovered.recovered_from_drive = True
                    return recovered
            return None


class MockCalendar:
    def __init__(self, bundle: "MockToolBundle"):
        self.bundle = bundle

    async def book_call(self, action: ProposedAction, idempotency_key: str) -> Receipt:
        await self.bundle._tick()
        async with self.bundle.lock:
            if idempotency_key in self.bundle.calls:
                return Receipt(
                    ok=True,
                    external_ref=self.bundle.calls[idempotency_key]["ref"],
                    detail="Call already booked.",
                    duplicate_suppressed=True,
                )
            ref = f"evt_{uuid4().hex[:12]}"
            self.bundle.calls[idempotency_key] = {
                "ref": ref,
                "client_id": action.client_id,
                "subject": action.subject,
            }
            return Receipt(ok=True, external_ref=ref, detail="15-minute call booked.")

    async def verify(self, external_ref: str) -> Receipt:
        async with self.bundle.lock:
            found = any(c["ref"] == external_ref for c in self.bundle.calls.values())
        return Receipt(ok=found, detail="Calendar event confirmed." if found else "Event not found.")


class MockDocs:
    """Captures generated reports without touching a real Google Doc."""

    def __init__(self, bundle: "MockToolBundle"):
        self.bundle = bundle

    async def append_report(
        self,
        entries: list[dict],
        idempotency_key: str,
        *,
        doc_id: str | None = None,
    ) -> Receipt:
        async with self.bundle.lock:
            if idempotency_key in self.bundle.doc_keys:
                return Receipt(
                    ok=True,
                    external_ref=doc_id,
                    detail="Demo report already appended.",
                    duplicate_suppressed=True,
                )
            self.bundle.doc_keys.add(idempotency_key)
            self.bundle.doc_reports.append(
                {"doc_id": doc_id, "key": idempotency_key, "entries": entries}
            )
        return Receipt(
            ok=True,
            external_ref=doc_id or "demo-doc",
            detail="Demo payment report prepared.",
        )


class MockToolBundle:
    """A complete, isolated tool environment for one run or one test."""

    def __init__(
        self,
        *,
        clients: list[ClientProfile],
        invoices: list[Invoice],
        drive_docs: list[Invoice] | None = None,
        payments: list[PaymentSignal] | None = None,
        messages: list[dict] | None = None,
        latency: float = 0.0,
    ):
        self.lock = asyncio.Lock()
        self.latency = latency
        self.clients = {c.id: c.model_copy(deep=True) for c in clients}
        self.invoices = [i.model_copy(deep=True) for i in invoices]
        self.drive_docs = [i.model_copy(deep=True) for i in (drive_docs or [])]
        self.payments = [p.model_copy(deep=True) for p in (payments or [])]
        self.messages = [dict(m) for m in (messages or [])]
        self.sent_messages: dict[str, dict] = {}
        self.calls: dict[str, dict] = {}
        self.payment_log: list[dict] = []
        self.log_keys: set[str] = set()
        self.doc_reports: list[dict] = []
        self.doc_keys: set[str] = set()

        self.mail = MockMail(self)
        self.sheets = MockSheets(self)
        self.drive = MockDrive(self)
        self.calendar = MockCalendar(self)
        self.docs = MockDocs(self)

    async def _tick(self) -> None:
        if self.latency:
            await asyncio.sleep(self.latency)

    def copy(self) -> "MockToolBundle":
        """Deep, independent copy - used for parallel evaluation scenarios."""

        return MockToolBundle(
            clients=list(self.clients.values()),
            invoices=self.invoices,
            drive_docs=self.drive_docs,
            payments=self.payments,
            messages=self.messages,
            latency=self.latency,
        )

    def snapshot(self) -> dict[str, int]:
        return {
            "emails_sent": len(self.sent_messages),
            "calls_booked": len(self.calls),
            "log_rows": len(self.payment_log),
            "doc_reports": len(self.doc_reports),
        }


def _apply_real_clients(clients: list[ClientProfile]) -> None:
    """Optionally replace sample .example addresses with real recipients.

    The file is local-only and never bundled with a deployment. Expected shape::

        {"acme": "owner@yourdomain.com", "northwind": {"email": "..."}}

    Unknown client ids and addresses without '@' are ignored.
    """

    default_path = Path(__file__).resolve().parents[2] / "real_clients.json"
    path = Path(os.environ.get("SETTLE_REAL_CLIENTS", str(default_path)))
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Could not read %s: %s", path, exc)
        return
    if not isinstance(data, dict):
        logger.warning("real_clients.json must contain a JSON object.")
        return

    by_id = {client.id: client for client in clients}
    for client_id, value in data.items():
        client = by_id.get(str(client_id))
        if client is None:
            continue
        email = value if isinstance(value, str) else None
        name = None
        if isinstance(value, dict):
            email = value.get("email")
            name = value.get("name")
        if isinstance(email, str) and "@" in email:
            client.email = email.strip()
        if isinstance(name, str) and name.strip():
            client.name = name.strip()


def build_demo_bundle(*, today: date | None = None, latency: float = 0.0) -> MockToolBundle:
    """The four clients from the pitch deck, plus realistic payment signals."""

    anchor = today or date.today()

    def inv(client_id: str, number: str, amount: float, due_days: int) -> Invoice:
        due = anchor - timedelta(days=due_days)
        return Invoice(
            id=f"inv-{number.lower()}",
            client_id=client_id,
            number=number,
            amount=amount,
            issued_at=due - timedelta(days=30),
            due_at=due,
        )

    clients = [
        ClientProfile(
            id="acme",
            name="Acme Studio",
            email="ap@acmestudio.example",
            payment_score=0.94,
            reminders_sent=0,
            tags=["reliable", "repeat-client"],
            timezone="America/New_York",
        ),
        ClientProfile(
            id="northwind",
            name="Northwind Co.",
            email="finance@northwind.example",
            payment_score=0.35,
            reminders_sent=1,
            tags=["repeat-offender"],
            timezone="America/Chicago",
        ),
        ClientProfile(
            id="brightlabs",
            name="Bright Labs",
            email="accounts@brightlabs.example",
            payment_score=0.72,
            reminders_sent=2,
            ignored_reminders=2,
            tags=["unresponsive"],
            timezone="Europe/London",
        ),
        ClientProfile(
            id="orbit",
            name="Orbit Media",
            email="billing@orbitmedia.example",
            payment_score=0.88,
            reminders_sent=1,
            tags=["sheet-missing"],
            timezone="Asia/Singapore",
        ),
    ]
    _apply_real_clients(clients)

    invoices = [
        inv("acme", "INV-1042", 1800.0, 3),
        inv("northwind", "INV-1043", 4200.0, 21),
        inv("brightlabs", "INV-1044", 2750.0, 9),
    ]
    drive_doc = inv("orbit", "INV-1045", 3200.0, 16)
    drive_doc.source = "drive"
    drive_doc.recovered_from_drive = True

    payments = [
        PaymentSignal(
            invoice_id="inv-1041",
            amount=950.0,
            received_at=anchor - timedelta(days=2),
            source="bank-feed",
        ),
    ]

    return MockToolBundle(
        clients=clients,
        invoices=invoices,
        drive_docs=[drive_doc],
        payments=payments,
        messages=[
            {
                "id": "msg-thread-1",
                "from": "finance@northwind.example",
                "subject": "Re: INV-1043",
                "snippet": "We have this in the next payment run.",
            }
        ],
        latency=latency,
    )


def build_scale_bundle(
    count: int = 200, *, today: date | None = None, latency: float = 0.0
) -> MockToolBundle:
    """Generate a large tenant for the concurrency/scalability check."""

    today = today or date.today()
    clients: list[ClientProfile] = []
    invoices: list[Invoice] = []
    for index in range(count):
        client_id = f"scale-{index:03d}"
        clients.append(
            ClientProfile(
                id=client_id,
                name=f"Client {index:03d}",
                email=f"ap{index:03d}@example.test",
                payment_score=0.9 if index % 3 else 0.4,
                reminders_sent=index % 3,
                timezone="UTC",
            )
        )
        invoices.append(
            Invoice(
                id=f"inv-scale-{index:03d}",
                client_id=client_id,
                number=f"INV-S{index:03d}",
                amount=100.0 + index,
                issued_at=today - timedelta(days=40),
                due_at=today - timedelta(days=3 + (index % 25)),
            )
        )
    return MockToolBundle(clients=clients, invoices=invoices, latency=latency)
