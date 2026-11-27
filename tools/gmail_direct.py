"""Direct Gmail API adapter for approval-first drafts.

Use this when you want real Gmail drafts but do not need the full Workspace
MCP stack. Authorize once with ``py -3.12 scripts/gmail_auth.py``, then start
the service with ``SETTLE_GMAIL_ENABLED=true`` and
``SETTLE_GMAIL_DRAFT_MODE=true``. Settle only creates drafts in that mode;
the human presses Send in Gmail. Every draft is guarded by the shared dedupe
port. Set ``SETTLE_GMAIL_DRAFT_MODE=false`` only if you explicitly want Settle
to send emails itself.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials

from ..config import Settings
from .base import DedupePort, MailPort, Receipt, ToolBundle
from .google_scopes import SCOPES

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


class GmailDirect(MailPort):
    def __init__(
        self,
        *,
        credentials_path: str,
        token_path: str,
        dedupe: DedupePort,
        dry_run: bool = False,
        draft_mode: bool = False,
        read_only: bool = False,
        test_recipient: str | None = None,
    ):
        self.credentials_path = Path(credentials_path)
        self.token_path = Path(token_path)
        self.dedupe = dedupe
        self.dry_run = dry_run
        self.draft_mode = draft_mode
        self.read_only = read_only
        self.test_recipient = test_recipient
        self._credentials: Credentials | None = None
        self._client = httpx.AsyncClient(timeout=20.0)

    async def _load_credentials(self) -> Credentials | None:
        if self.dry_run:
            return None
        if self._credentials is not None:
            return self._credentials
        if not self.token_path.exists():
            raise RuntimeError(
                "Gmail is not connected. Run: py -3.12 scripts/gmail_auth.py"
            )
        credentials = Credentials.from_authorized_user_file(
            str(self.token_path), SCOPES
        )
        if credentials.expired and credentials.refresh_token:
            await asyncio.to_thread(credentials.refresh, GoogleRequest())
            try:
                self.token_path.write_text(credentials.to_json(), encoding="utf-8")
            except OSError:
                # Cloud Run mounts the token as a read-only secret. The refreshed
                # token stays in memory for this instance; the refresh token in
                # the secret is enough for the next cold start.
                pass
        if not credentials.token:
            raise RuntimeError("Gmail token is invalid. Re-run scripts/gmail_auth.py.")
        self._credentials = credentials
        return credentials

    async def _headers(self) -> dict[str, str]:
        credentials = await self._load_credentials()
        if credentials is None:
            return {}
        return {"Authorization": f"Bearer {credentials.token}"}

    @staticmethod
    def _detail(exc: Exception) -> str:
        text = str(exc)
        return text[:300]

    async def list_messages(self) -> list[dict]:
        if self.dry_run:
            return []
        try:
            response = await self._client.get(
                f"{GMAIL_BASE}/messages",
                headers=await self._headers(),
                params={"maxResults": 100},
            )
            response.raise_for_status()
            payload = response.json()
            return payload.get("messages", []) if isinstance(payload, dict) else []
        except Exception:
            return []

    async def list_invoice_emails(self, max_results: int = 50) -> list[dict[str, Any]]:
        """Read the real inbox and pull invoice numbers, dates and amounts.

        This is read-only. It never modifies, labels or deletes a message.
        """

        if self.dry_run:
            return []
        try:
            headers = await self._headers()
            listing = await self._client.get(
                f"{GMAIL_BASE}/messages",
                headers=headers,
                params={"maxResults": max_results},
            )
            listing.raise_for_status()
            ids = [
                item.get("id")
                for item in listing.json().get("messages", [])
                if isinstance(item, dict) and item.get("id")
            ]
        except Exception:
            return []

        semaphore = asyncio.Semaphore(8)

        async def fetch(message_id: str) -> dict[str, Any] | None:
            async with semaphore:
                try:
                    response = await self._client.get(
                        f"{GMAIL_BASE}/messages/{message_id}",
                        headers=headers,
                        params={"format": "metadata"},
                    )
                    response.raise_for_status()
                    payload = response.json()
                except Exception:
                    return None
            metadata = {
                str(h.get("name", "")).lower(): h.get("value", "")
                for h in payload.get("payload", {}).get("headers", [])
            }
            subject = str(metadata.get("subject", ""))
            text = f"{subject} {payload.get('snippet', '')}"
            # Require a digit so the word "invoice" is not mistaken for an id.
            invoice_match = re.search(
                r"\bINV[-\s#]*([A-Z0-9-]*\d[A-Z0-9-]*)\b", text, re.IGNORECASE
            )
            date_match = re.search(
                r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b",
                text,
            )
            amount_match = re.search(
                r"(?:(?:USD\s*|\$|£|€)\s*([\d,]+(?:\.\d{2})?)"
                r"|\b(\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+\.\d{2})\b)",
                text,
            )
            amount = ""
            if amount_match:
                amount = amount_match.group(1) or amount_match.group(2) or ""
            return {
                "id": message_id,
                "subject": subject,
                "from": metadata.get("from", ""),
                "date": metadata.get("date", ""),
                "invoice": f"INV-{invoice_match.group(1).upper()}" if invoice_match else "",
                "invoice_date": date_match.group(1) if date_match else "",
                "amount": amount,
                "snippet": payload.get("snippet", "")[:240],
            }

        results = await asyncio.gather(*(fetch(mid) for mid in ids))
        return [item for item in results if item is not None]

    async def send(self, action: Any, idempotency_key: str) -> Receipt:
        """Create a Gmail draft (or send only if draft_mode is explicitly off)."""

        if self.read_only:
            return Receipt(
                ok=False,
                detail="Gmail is in read-only mode. No draft was created.",
            )

        if not await self.dedupe.claim(f"gmail:{idempotency_key}"):
            return Receipt(
                ok=True,
                detail="Duplicate suppressed by idempotency key.",
                duplicate_suppressed=True,
            )

        recipient = self.test_recipient or getattr(action, "recipient", "") or action.client_id
        if "@" not in recipient:
            return Receipt(ok=False, detail=f"No email address for {action.client_id}.")

        if self.dry_run:
            verb = "draft" if self.draft_mode else "email"
            return Receipt(
                ok=True,
                external_ref=f"dry_{idempotency_key[-12:]}",
                detail=f"Dry run: would create a {verb} for {recipient}.",
            )

        message = EmailMessage()
        message["Subject"] = action.subject or f"Invoice {action.invoice_number}"
        message["To"] = recipient
        message["X-Settle-Action-Id"] = action.id
        message.set_content(action.body or "")
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")

        if self.draft_mode:
            try:
                response = await self._client.post(
                    f"{GMAIL_BASE}/drafts",
                    headers=await self._headers(),
                    json={"message": {"raw": raw}},
                )
                response.raise_for_status()
                payload = response.json()
                draft_id = payload.get("id") if isinstance(payload, dict) else None
                if not draft_id:
                    return Receipt(ok=False, detail="Gmail returned no draft id.")
                return Receipt(
                    ok=True,
                    external_ref=draft_id,
                    detail=f"Draft saved in Gmail for {recipient}. Nothing was sent.",
                )
            except Exception as exc:
                return Receipt(ok=False, detail=f"Gmail draft failed: {self._detail(exc)}")

        try:
            response = await self._client.post(
                f"{GMAIL_BASE}/messages/send",
                headers=await self._headers(),
                json={"raw": raw},
            )
            response.raise_for_status()
            payload = response.json()
            message_id = payload.get("id") if isinstance(payload, dict) else None
            if not message_id:
                return Receipt(ok=False, detail="Gmail returned no message id.")
            return Receipt(
                ok=True,
                external_ref=message_id,
                detail=f"Email sent via Gmail to {recipient}.",
            )
        except Exception as exc:
            return Receipt(ok=False, detail=f"Gmail send failed: {self._detail(exc)}")

    async def verify(self, external_ref: str) -> Receipt:
        if self.dry_run:
            return Receipt(ok=True, detail="Dry run verified.")
        if self.draft_mode:
            try:
                response = await self._client.get(
                    f"{GMAIL_BASE}/drafts/{external_ref}",
                    headers=await self._headers(),
                )
                response.raise_for_status()
                payload = response.json()
                ok = bool(payload.get("id")) and bool(payload.get("message"))
                return Receipt(
                    ok=ok,
                    detail=(
                        "Draft confirmed in Gmail. It is waiting for you to send it."
                        if ok
                        else "Draft could not be confirmed."
                    ),
                )
            except Exception as exc:
                return Receipt(
                    ok=False,
                    detail=f"Gmail draft verification failed: {self._detail(exc)}",
                )
        try:
            response = await self._client.get(
                f"{GMAIL_BASE}/messages/{external_ref}",
                headers=await self._headers(),
                params={"format": "metadata"},
            )
            response.raise_for_status()
            payload = response.json()
            labels = payload.get("labelIds", []) if isinstance(payload, dict) else []
            ok = bool(payload.get("id")) and "SENT" in labels
            return Receipt(
                ok=ok,
                detail="Delivery confirmed by Gmail." if ok else "Message is not in Sent.",
            )
        except Exception as exc:
            return Receipt(ok=False, detail=f"Gmail verification failed: {self._detail(exc)}")

    async def aclose(self) -> None:
        await self._client.aclose()


def build_gmail_bundle(
    *, base: ToolBundle, settings: Settings, dedupe: DedupePort
) -> ToolBundle:
    """Replace mail and add Google Docs/Sheets; keep the existing tool ports."""

    from .google_docs import build_google_docs
    from .google_sheets import build_google_sheets

    return ToolBundle(
        mail=GmailDirect(
            credentials_path=settings.gmail_credentials_path,
            token_path=settings.gmail_token_path,
            dedupe=dedupe,
            dry_run=settings.gmail_dry_run,
            draft_mode=settings.gmail_draft_mode,
            read_only=settings.gmail_read_only,
            test_recipient=settings.gmail_test_recipient,
        ),
        sheets=base.sheets,
        drive=base.drive,
        calendar=base.calendar,
        docs=build_google_docs(settings, dedupe),
        invoice_sheet=build_google_sheets(settings, dedupe),
    )
