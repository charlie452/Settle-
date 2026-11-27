"""Google Docs report writer for Settle runs.

Uses the same OAuth token as the Gmail draft adapter. It appends a plain-English
payment status report to a Google Doc; it never creates or sends email.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials

from ..config import Settings
from .base import DedupePort, DocPort, Receipt
from .google_scopes import SCOPES

DOCS_BASE = "https://docs.googleapis.com/v1/documents"


def format_report(entries: list[dict], run_id: str) -> str:
    """Turn report rows into text a non-technical person can read."""

    stamp = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    lines = [
        f"Settle payment report — {stamp}",
        f"Run: {run_id}",
        "",
    ]
    for row in entries:
        amount = row.get("amount") or "—"
        paid = row.get("paid_amount")
        if paid:
            amount = f"{amount} ({paid} received)"
        lines.append(
            f"• {row.get('client', 'Client')} — {row.get('invoice', 'Invoice')} "
            f"({amount}): {row.get('status', 'Needs review')}. "
            f"Next: {row.get('next_step', 'Check this invoice.')}"
        )
    lines.extend(
        [
            "",
            "Drafts are prepared for your review. Nothing is sent unless you send it in Gmail.",
            "",
        ]
    )
    return "\n".join(lines)


class GoogleDocsDirect(DocPort):
    def __init__(
        self,
        *,
        doc_id: str | None,
        credentials_path: str,
        token_path: str,
        dedupe: DedupePort,
        dry_run: bool = False,
    ):
        self.doc_id = doc_id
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
                "Google Docs is not connected. Run: py -3.12 scripts/gmail_auth.py"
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

    async def append_report(
        self,
        entries: list[dict],
        idempotency_key: str,
        *,
        doc_id: str | None = None,
    ) -> Receipt:
        target = doc_id or self.doc_id
        if not target:
            return Receipt(ok=False, detail="No Google Doc configured for this run.")

        key = f"gdoc-report:{target}:{idempotency_key}"
        if not await self.dedupe.claim(key):
            return Receipt(
                ok=True,
                external_ref=target,
                detail="Google Doc report already appended; duplicate prevented.",
                duplicate_suppressed=True,
            )

        text = format_report(entries, idempotency_key)
        if self.dry_run:
            return Receipt(
                ok=True,
                external_ref=f"dry_{target[-12:]}",
                detail="Dry run: would append a payment report to Google Docs.",
            )

        try:
            headers = await self._headers()
            get_response = await self._client.get(f"{DOCS_BASE}/{target}", headers=headers)
            get_response.raise_for_status()
            body = get_response.json().get("body", {})
            content = body.get("content", [])
            end_index = int(content[-1].get("endIndex", 1)) if content else 1
            insert_index = max(1, end_index - 1)
            payload = ("\n" if end_index > 1 else "") + text + "\n"

            update_response = await self._client.post(
                f"{DOCS_BASE}/{target}:batchUpdate",
                headers=headers,
                json={
                    "requests": [
                        {
                            "insertText": {
                                "location": {"index": insert_index},
                                "text": payload,
                            }
                        }
                    ]
                },
            )
            update_response.raise_for_status()
            return Receipt(
                ok=True,
                external_ref=target,
                detail="Plain-English payment report appended to Google Doc.",
            )
        except Exception as exc:
            return Receipt(ok=False, detail=f"Google Doc update failed: {self._detail(exc)}")

    async def aclose(self) -> None:
        await self._client.aclose()


def build_google_docs(
    settings: Settings, dedupe: DedupePort
) -> GoogleDocsDirect | None:
    """Return a Docs adapter only when a report Doc is configured."""
    doc_id = settings.google_doc_id or settings.workspace_audit_doc_id
    if not doc_id:
        return None
    return GoogleDocsDirect(
        doc_id=doc_id,
        credentials_path=settings.gmail_credentials_path,
        token_path=settings.gmail_token_path,
        dedupe=dedupe,
        dry_run=settings.gmail_dry_run,
    )
