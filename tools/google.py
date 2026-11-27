"""Production adapters for Google Workspace via an MCP tool gateway.

The agent code never imports google libraries directly: it depends on the
ports in ``settle.tools.base``. To go live you deploy an MCP gateway that
exposes Gmail, Sheets, Drive and Calendar tools and set::

    SETTLE_MCP_GATEWAY_URL=https://your-gateway/run
    SETTLE_MCP_TOKEN=...
    SETTLE_STORE_BACKEND=firestore

Gemini is optional: without a key the deterministic policy produces identical,
auditable decisions. With a key it only enriches the wording of rationales -
never the decision itself, so the audit trail stays meaningful.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import httpx

from ..models import ClientProfile, Invoice, PaymentSignal, ProposedAction
from .base import DedupePort, MailPort, Receipt, SheetPort, DrivePort, CalendarPort, ToolBundle


class McpGateway:
    """JSON-RPC client for an MCP server using Streamable HTTP.

    Performs the required ``initialize`` handshake, keeps the returned
    ``Mcp-Session-Id``, and accepts both JSON and SSE responses.
    """

    ACCEPT = "application/json, text/event-stream"

    def __init__(
        self,
        url: str,
        token: str | None = None,
        timeout: float = 15.0,
        audience: str | None = None,
    ):
        self.url = url
        self.timeout = timeout
        self.audience = audience
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={
                "Accept": self.ACCEPT,
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
        )
        self._request_id = 0
        self._session_id: str | None = None
        self._initialized = False
        self._init_lock = asyncio.Lock()

    async def _auth_headers(self) -> dict[str, str]:
        """Mint a fresh Cloud Run ID token when SETTLE_MCP_AUDIENCE is set."""

        if not self.audience:
            return {}
        import google.auth.transport.requests  # type: ignore[import-not-found]
        from google.oauth2 import id_token  # type: ignore[import-not-found]

        request = google.auth.transport.requests.Request()
        token = await asyncio.to_thread(id_token.fetch_id_token, request, self.audience)
        return {"Authorization": f"Bearer {token}"}

    async def _headers(self) -> dict[str, str]:
        headers = {"Accept": self.ACCEPT, **await self._auth_headers()}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    @staticmethod
    def _payload(response: httpx.Response) -> dict[str, Any]:
        text = response.text.strip()
        if not text:
            return {}
        if "text/event-stream" in response.headers.get("content-type", ""):
            frames: list[dict[str, Any]] = []
            for line in text.splitlines():
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data and data != "[DONE]":
                        try:
                            frames.append(json.loads(data))
                        except ValueError:
                            continue
            return frames[-1] if frames else {}
        try:
            result = response.json()
        except ValueError:
            return {}
        return result if isinstance(result, dict) else {}

    @staticmethod
    def _raise_for_error(payload: dict[str, Any], context: str) -> None:
        error = payload.get("error")
        if error:
            raise RuntimeError(f"MCP {context} failed: {error}")

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            self._request_id += 1
            response = await self._client.post(
                self.url,
                headers=await self._headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": self._request_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "settle", "version": "0.1.0"},
                    },
                },
            )
            response.raise_for_status()
            session_id = response.headers.get("mcp-session-id")
            if session_id:
                self._session_id = session_id
            self._raise_for_error(self._payload(response), "initialize")

            await self._client.post(
                self.url,
                headers=await self._headers(),
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            self._initialized = True

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        await self._ensure_initialized()
        self._request_id += 1
        response = await self._client.post(
            self.url,
            headers=await self._headers(),
            json={
                "jsonrpc": "2.0",
                "id": self._request_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        response.raise_for_status()
        payload = self._payload(response)
        self._raise_for_error(payload, f"tool {name}")
        result = payload.get("result", {})
        if not isinstance(result, dict):
            return result
        texts = [
            part.get("text", "")
            for part in result.get("content", [])
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        raw = "\n".join(texts)
        if result.get("isError"):
            raise RuntimeError(f"MCP tool {name} returned an error: {raw or result}")
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return raw

    async def aclose(self) -> None:
        await self._client.aclose()


class _GatewayAdapter:
    def __init__(self, gateway: McpGateway, dedupe: DedupePort, tenant_id: str):
        self.gateway = gateway
        self.dedupe = dedupe
        self.tenant_id = tenant_id


class GoogleMail(_GatewayAdapter, MailPort):
    async def list_messages(self) -> list[dict]:
        result = await self.gateway.call_tool(
            "gmail_list_messages", {"tenant_id": self.tenant_id, "max_results": 100}
        )
        return result if isinstance(result, list) else []

    async def send(self, action: ProposedAction, idempotency_key: str) -> Receipt:
        if not await self.dedupe.claim(f"mail:{idempotency_key}"):
            return Receipt(ok=True, detail="Duplicate suppressed.", duplicate_suppressed=True)
        result = await self.gateway.call_tool(
            "gmail_send_message",
            {
                "tenant_id": self.tenant_id,
                "to": action.client_id,
                "subject": action.subject,
                "body": action.body,
            },
        )
        ref = result.get("id") if isinstance(result, dict) else str(result)
        return Receipt(ok=True, external_ref=ref, detail="Email sent via Gmail.")

    async def verify(self, external_ref: str) -> Receipt:
        result = await self.gateway.call_tool(
            "gmail_get_message", {"tenant_id": self.tenant_id, "id": external_ref}
        )
        ok = bool(result)
        return Receipt(ok=ok, detail="Delivery confirmed." if ok else "Message not found.")


class GoogleSheets(_GatewayAdapter, SheetPort):
    async def list_invoices(self) -> list[Invoice]:
        rows = await self.gateway.call_tool(
            "sheets_list_invoices", {"tenant_id": self.tenant_id}
        )
        return [Invoice(**row) for row in rows] if isinstance(rows, list) else []

    async def list_clients(self) -> list[ClientProfile]:
        rows = await self.gateway.call_tool(
            "sheets_list_clients", {"tenant_id": self.tenant_id}
        )
        return [ClientProfile(**row) for row in rows] if isinstance(rows, list) else []

    async def list_payments(self) -> list[PaymentSignal]:
        rows = await self.gateway.call_tool(
            "sheets_list_payments", {"tenant_id": self.tenant_id}
        )
        return [PaymentSignal(**row) for row in rows] if isinstance(rows, list) else []

    async def append_payment_log(self, action: ProposedAction) -> Receipt:
        if not await self.dedupe.claim(f"log:{action.idempotency_key}"):
            return Receipt(ok=True, detail="Already logged.", duplicate_suppressed=True)
        await self.gateway.call_tool(
            "sheets_append_row",
            {
                "tenant_id": self.tenant_id,
                "sheet": "settle_audit",
                "row": {
                    "invoice_id": action.invoice_id,
                    "client_id": action.client_id,
                    "action": action.kind.value,
                    "amount": action.amount,
                },
            },
        )
        return Receipt(ok=True, detail="Logged to Sheets.")


class GoogleDrive(_GatewayAdapter, DrivePort):
    async def search_invoice(self, client_id: str) -> Invoice | None:
        result = await self.gateway.call_tool(
            "drive_search_invoice", {"tenant_id": self.tenant_id, "client_id": client_id}
        )
        if not result:
            return None
        invoice = Invoice(**result)
        invoice.source = "drive"
        invoice.recovered_from_drive = True
        return invoice


class GoogleCalendar(_GatewayAdapter, CalendarPort):
    async def book_call(self, action: ProposedAction, idempotency_key: str) -> Receipt:
        if not await self.dedupe.claim(f"calendar:{idempotency_key}"):
            return Receipt(ok=True, detail="Call already booked.", duplicate_suppressed=True)
        result = await self.gateway.call_tool(
            "calendar_create_event",
            {
                "tenant_id": self.tenant_id,
                "title": action.subject,
                "attendee": action.client_id,
                "duration_minutes": 15,
            },
        )
        ref = result.get("id") if isinstance(result, dict) else str(result)
        return Receipt(ok=True, external_ref=ref, detail="Call booked.")

    async def verify(self, external_ref: str) -> Receipt:
        result = await self.gateway.call_tool(
            "calendar_get_event", {"tenant_id": self.tenant_id, "id": external_ref}
        )
        ok = bool(result)
        return Receipt(ok=ok, detail="Calendar event confirmed." if ok else "Event not found.")


def build_google_bundle(*, tenant_id: str, dedupe: DedupePort) -> tuple[ToolBundle, McpGateway]:
    """Factory used by the app when SETTLE_MCP_GATEWAY_URL is configured."""

    url = os.environ["SETTLE_MCP_GATEWAY_URL"]
    gateway = McpGateway(
        url,
        os.environ.get("SETTLE_MCP_TOKEN"),
        audience=os.environ.get("SETTLE_MCP_AUDIENCE"),
    )
    return (
        ToolBundle(
            mail=GoogleMail(gateway, dedupe, tenant_id),
            sheets=GoogleSheets(gateway, dedupe, tenant_id),
            drive=GoogleDrive(gateway, dedupe, tenant_id),
            calendar=GoogleCalendar(gateway, dedupe, tenant_id),
        ),
        gateway,
    )


async def enrich_rationale(text: str, api_key: str, model: str) -> str | None:
    """Optional Gemini wording pass. Never changes the decision itself."""

    try:
        import google.generativeai as genai  # type: ignore[import-not-found]
    except ImportError:
        return None
    genai.configure(api_key=api_key)
    response = await genai.GenerativeModel(model).generate_content_async(
        f"Rewrite this collection rationale in one warm, professional sentence. "
        f"Do not change its meaning or add facts:\n{text}"
    )
    return (response.text or "").strip() or None
