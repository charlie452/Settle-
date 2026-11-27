"""Google Sheets adapter for the human-reviewed invoice date list.

Uses the same OAuth token as Gmail and Docs. Writes only to the configured
spreadsheet, in a dedicated 'InvoiceDates' tab, and never touches other tabs.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials

from ..config import Settings
from .base import DedupePort, Receipt
from .google_scopes import SCOPES

SHEETS_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
TAB = "InvoiceDates"
HEADER = ["Invoice", "Client", "Invoice date", "Due date", "Status", "Next step", "Amount"]
COLUMN_INDEX = {name.lower(): idx for idx, name in enumerate(HEADER)}


class GoogleSheetsDirect:
    def __init__(
        self,
        *,
        spreadsheet_id: str | None,
        credentials_path: str,
        token_path: str,
        dedupe: DedupePort,
        dry_run: bool = False,
    ):
        self.spreadsheet_id = spreadsheet_id
        self.credentials_path = Path(credentials_path)
        self.token_path = Path(token_path)
        self.dedupe = dedupe
        self.dry_run = dry_run
        self._credentials: Credentials | None = None
        self._client = httpx.AsyncClient(timeout=20.0)

    async def _load_credentials(self) -> Credentials | None:
        if self.dry_run:
            return None
        if self._credentials is not None:
            return self._credentials
        if not self.token_path.exists():
            raise RuntimeError(
                "Google Sheets is not connected. Run: py -3.12 scripts/gmail_auth.py"
            )
        credentials = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
        if credentials.expired and credentials.refresh_token:
            await asyncio.to_thread(credentials.refresh, GoogleRequest())
            try:
                self.token_path.write_text(credentials.to_json(), encoding="utf-8")
            except OSError:
                # Read-only Secret Manager mount on Cloud Run.
                pass
        if not credentials.token:
            raise RuntimeError("Google token is invalid. Re-run scripts/gmail_auth.py.")
        self._credentials = credentials
        return credentials

    async def _headers(self) -> dict[str, str]:
        credentials = await self._load_credentials()
        if credentials is None:
            return {}
        return {"Authorization": f"Bearer {credentials.token}"}

    @staticmethod
    def _detail(exc: Exception) -> str:
        return str(exc)[:300]

    def _require_id(self) -> str | None:
        return self.spreadsheet_id

    async def _ensure_tab(self, headers: dict[str, str]) -> None:
        response = await self._client.get(
            f"{SHEETS_BASE}/{self.spreadsheet_id}", headers=headers
        )
        response.raise_for_status()
        payload = response.json()
        titles = {
            sheet.get("properties", {}).get("title")
            for sheet in payload.get("sheets", [])
        }
        if TAB in titles:
            return
        response = await self._client.post(
            f"{SHEETS_BASE}/{self.spreadsheet_id}:batchUpdate",
            headers=headers,
            json={"requests": [{"addSheet": {"properties": {"title": TAB}}}]},
        )
        response.raise_for_status()

    async def _read_values(self) -> list[list[str]]:
        sheet_id = self._require_id()
        if not sheet_id or self.dry_run:
            return []
        headers = await self._headers()
        await self._ensure_tab(headers)
        response = await self._client.get(
            f"{SHEETS_BASE}/{sheet_id}/values/{TAB}!A1:G500",
            headers=headers,
        )
        response.raise_for_status()
        return response.json().get("values", [])

    @staticmethod
    def _rows_from_values(values: list[list[str]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for index, row in enumerate(values[1:], start=2):
            padded = list(row) + [""] * (len(HEADER) - len(row))
            item = {name: padded[i] for i, name in enumerate(HEADER)}
            item["_row"] = index
            rows.append(item)
        return rows

    async def read_rows(self) -> list[dict[str, Any]]:
        try:
            return self._rows_from_values(await self._read_values())
        except Exception:
            return []

    async def append_invoice_rows(
        self, rows: list[dict[str, Any]], idempotency_key: str
    ) -> Receipt:
        sheet_id = self._require_id()
        if not sheet_id:
            return Receipt(ok=False, detail="No invoice spreadsheet configured.")
        if not rows:
            return Receipt(ok=True, external_ref=sheet_id, detail="No invoice rows to add.")

        key = f"sheet-rows:{sheet_id}:{idempotency_key}"
        if not await self.dedupe.claim(key):
            return Receipt(
                ok=True,
                external_ref=sheet_id,
                detail="Invoice dates already written; duplicate prevented.",
                duplicate_suppressed=True,
            )

        if self.dry_run:
            return Receipt(
                ok=True,
                external_ref=f"dry_{sheet_id[-10:]}",
                detail=f"Dry run: would add {len(rows)} invoice rows to Google Sheets.",
            )

        try:
            headers = await self._headers()
            await self._ensure_tab(headers)
            raw_values = await self._read_values()
            existing = self._rows_from_values(raw_values)
            values: list[list[str]] = []
            if not raw_values:
                values.append(HEADER)
            known = {row.get("Invoice", "") for row in existing}
            for row in rows:
                invoice = str(row.get("invoice", "")).strip()
                if not invoice or invoice in known:
                    continue
                known.add(invoice)
                values.append(
                    [
                        invoice,
                        str(row.get("client", "")),
                        str(row.get("invoice_date", "")),
                        str(row.get("due_date", "")),
                        str(row.get("status", "Payment pending")),
                        str(row.get("next_step", "")),
                        str(row.get("amount", "")),
                    ]
                )
            if len(values) == (1 if not raw_values else 0):
                return Receipt(
                    ok=True,
                    external_ref=sheet_id,
                    detail="Invoice dates are already up to date.",
                    duplicate_suppressed=True,
                )
            response = await self._client.post(
                f"{SHEETS_BASE}/{sheet_id}/values/{TAB}!A:G:append",
                headers=headers,
                params={"valueInputOption": "USER_ENTERED"},
                json={"values": values},
            )
            response.raise_for_status()
            updated = response.json().get("updates", {}).get("updatedRows", len(values) - 1)
            return Receipt(
                ok=True,
                external_ref=sheet_id,
                detail=f"Added {updated} invoice date rows to Google Sheets.",
            )
        except Exception as exc:
            return Receipt(ok=False, detail=f"Google Sheets update failed: {self._detail(exc)}")

    async def apply_edit(
        self, *, invoice: str, column: str, value: str, idempotency_key: str
    ) -> Receipt:
        """Update one cell for one invoice. Column names match HEADER."""
        sheet_id = self._require_id()
        if not sheet_id:
            return Receipt(ok=False, detail="No invoice spreadsheet configured.")
        col = COLUMN_INDEX.get(column.strip().lower())
        if col is None:
            return Receipt(ok=False, detail=f"Unknown column: {column}.")
        if self.dry_run:
            return Receipt(
                ok=True,
                external_ref=sheet_id,
                detail=f"Dry run: would set {invoice} {column} to {value}.",
            )

        key = f"sheet-edit:{sheet_id}:{idempotency_key}"
        if not await self.dedupe.claim(key):
            return Receipt(
                ok=True,
                external_ref=sheet_id,
                detail="That edit was already applied.",
                duplicate_suppressed=True,
            )

        try:
            headers = await self._headers()
            rows = await self.read_rows()
            match = next(
                (r for r in rows if str(r.get("Invoice", "")).strip().lower() == invoice.strip().lower()),
                None,
            )
            if match is None:
                return Receipt(ok=False, detail=f"Invoice {invoice} is not in the Sheet.")
            row_number = int(match["_row"])
            letter = chr(ord("A") + col)
            response = await self._client.put(
                f"{SHEETS_BASE}/{sheet_id}/values/{TAB}!{letter}{row_number}",
                headers=headers,
                params={"valueInputOption": "USER_ENTERED"},
                json={"values": [[str(value)]]},
            )
            response.raise_for_status()
            return Receipt(
                ok=True,
                external_ref=sheet_id,
                detail=f"Updated {invoice}: {column} is now {value}.",
            )
        except Exception as exc:
            return Receipt(ok=False, detail=f"Google Sheets edit failed: {self._detail(exc)}")

    async def aclose(self) -> None:
        await self._client.aclose()


def build_google_sheets(settings: Settings, dedupe: DedupePort) -> GoogleSheetsDirect | None:
    sheet_id = settings.google_sheet_id
    if not sheet_id:
        return None
    return GoogleSheetsDirect(
        spreadsheet_id=sheet_id,
        credentials_path=settings.gmail_credentials_path,
        token_path=settings.gmail_token_path,
        dedupe=dedupe,
        dry_run=settings.gmail_dry_run,
    )
