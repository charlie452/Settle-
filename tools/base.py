"""Ports for the external systems Settle talks to."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from ..models import ClientProfile, Invoice, PaymentSignal, ProposedAction


@dataclass(frozen=True)
class Receipt:
    ok: bool
    external_ref: str | None = None
    detail: str = ""
    duplicate_suppressed: bool = False


class MailPort(ABC):
    @abstractmethod
    async def list_messages(self) -> list[dict]: ...

    @abstractmethod
    async def send(self, action: ProposedAction, idempotency_key: str) -> Receipt: ...

    @abstractmethod
    async def verify(self, external_ref: str) -> Receipt: ...


class SheetPort(ABC):
    @abstractmethod
    async def list_invoices(self) -> list[Invoice]: ...

    @abstractmethod
    async def list_clients(self) -> list[ClientProfile]: ...

    @abstractmethod
    async def list_payments(self) -> list[PaymentSignal]: ...

    @abstractmethod
    async def append_payment_log(self, action: ProposedAction) -> Receipt: ...


class DrivePort(ABC):
    @abstractmethod
    async def search_invoice(self, client_id: str) -> Invoice | None: ...


class CalendarPort(ABC):
    @abstractmethod
    async def book_call(self, action: ProposedAction, idempotency_key: str) -> Receipt: ...

    @abstractmethod
    async def verify(self, external_ref: str) -> Receipt: ...


class DocPort(ABC):
    @abstractmethod
    async def append_report(
        self,
        entries: list[dict],
        idempotency_key: str,
        *,
        doc_id: str | None = None,
    ) -> Receipt: ...


class DedupePort(ABC):
    """Shared, cross-instance idempotency - prevents double-sends on retries."""

    @abstractmethod
    async def claim(self, key: str) -> bool:
        """Return True only for the first caller that claims ``key``."""


@dataclass
class ToolBundle:
    mail: MailPort
    sheets: SheetPort
    drive: DrivePort
    calendar: CalendarPort
    docs: DocPort | None = None
    invoice_sheet: Any = None
