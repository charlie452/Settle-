"""FastAPI service: stateless, async, Cloud-Run-ready.

Run locally::

    py -3.12 -m uvicorn settle.main:app --host 127.0.0.1 --port 8080

Deploy on Cloud Run with the included Dockerfile; the container listens on
``$PORT`` and needs no writable filesystem for state.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .agents import Orchestrator
from .assistant import answer_question
from .audit import verify_chain
from .config import Settings, get_settings
from .errors import ConflictError, NotFoundError, SettleError, ValidationError
from .evaluation import evaluate
from .metrics import Metrics
from .models import (
    ApprovalRequest,
    AssistantAnswer,
    AssistantQuestion,
    GmailModeRequest,
    Run,
    RunCreate,
    SheetEditRequest,
)
from .store.memory import MemoryStore
from .tools.mock import build_demo_bundle
from . import __version__

logger = logging.getLogger("settle")

TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
GOOGLE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,150}$")
PUBLIC_PATHS = {"/", "/health", "/ready", "/metrics", "/favicon.ico"}


class RateLimiter:
    """Fixed-window counter per tenant. Cheap, bounded and async-safe."""

    def __init__(self, limit: int, window: float = 60.0):
        self.limit = limit
        self.window = window
        self._lock = asyncio.Lock()
        self._buckets: dict[str, tuple[float, int]] = {}

    async def allow(self, key: str) -> bool:
        now = time.monotonic()
        async with self._lock:
            start, count = self._buckets.get(key, (now, 0))
            if now - start >= self.window:
                start, count = now, 0
            if count >= self.limit:
                self._buckets[key] = (start, count)
                return False
            self._buckets[key] = (start, count + 1)
            if len(self._buckets) > 5000:
                stale = [k for k, (s, _) in self._buckets.items() if now - s >= self.window]
                for k in stale[: len(self._buckets) - 5000]:
                    self._buckets.pop(k, None)
            return True


def _tenant(request: Request, requested: str | None = None) -> str:
    settings: Settings = request.app.state.settings
    tenant = requested or request.headers.get(settings.tenant_header) or settings.default_tenant
    if not TENANT_RE.match(tenant):
        raise ValidationError("tenant_id must be 1-64 alphanumeric, '-' or '_' characters.")
    return tenant


def _tools_for(request: Request, run: Run):
    app = request.app
    if run.id in app.state.run_tools:
        return app.state.run_tools[run.id]
    return app.state.tools


def _google_id(value: str | None, label: str) -> str | None:
    """Accept a raw Google id or a share URL and return the id."""

    if not value:
        return None
    text = value.strip()
    for pattern in (r"/d/([A-Za-z0-9_-]+)", r"/folders/([A-Za-z0-9_-]+)", r"[?&]id=([A-Za-z0-9_-]+)"):
        match = re.search(pattern, text)
        if match:
            text = match.group(1)
            break
    if not GOOGLE_ID_RE.match(text):
        raise ValidationError(f"{label} must be a Google id or share URL.")
    return text


async def _release_run_tools(request: Request, run_id: str) -> None:
    gateway = request.app.state.run_gateways.pop(run_id, None)
    if gateway is not None:
        await gateway.aclose()
    request.app.state.run_tools.pop(run_id, None)


async def _idempotent(
    request: Request,
    *,
    tenant: str,
    scope: str,
    operation: Callable[[], Awaitable[Any]],
) -> Any:
    """Return a cached response for replayed Idempotency-Key headers."""

    key = request.headers.get("idempotency-key")
    if not key:
        return await operation()
    store: MemoryStore = request.app.state.store
    full_key = f"{tenant}:{scope}:{key}"
    cached = await store.get_idem(full_key)
    if cached is not None:
        return JSONResponse(content=cached)

    if not await store.claim(f"idem-claim:{full_key}"):
        for _ in range(100):
            await asyncio.sleep(0.01)
            cached = await store.get_idem(full_key)
            if cached is not None:
                return JSONResponse(content=cached)
        raise ConflictError("A request with this idempotency key is still running.")

    result = await operation()
    await store.set_idem(full_key, jsonable_encoder(result))
    return result


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
    store = MemoryStore()
    metrics = Metrics()
    app.state.settings = settings
    app.state.store = store
    app.state.metrics = metrics
    app.state.orchestrator = Orchestrator(settings=settings, store=store, metrics=metrics)
    app.state.limiter = RateLimiter(settings.rate_limit_per_minute)
    app.state.tools = build_demo_bundle()
    app.state.run_tools: dict[str, Any] = {}
    app.state.run_gateways: dict[str, Any] = {}

    gateway = None
    mail_client = None
    invoice_sheet_client = None
    if os.environ.get("SETTLE_MCP_GATEWAY_URL"):
        # The store supplies cross-instance deduplication once swapped for Redis.
        if settings.mcp_mode == "workspace":
            from .tools.workspace import build_workspace_bundle

            bundle, gateway = build_workspace_bundle(settings=settings, dedupe=store)
            logger.info("Using Google Workspace MCP gateway (Sheets/Drive/Gmail/Calendar).")
        else:
            from .tools.google import build_google_bundle

            bundle, gateway = build_google_bundle(
                tenant_id=settings.default_tenant, dedupe=store
            )
            logger.info("Using generic MCP tool gateway.")
        app.state.tools = bundle

    if settings.gmail_enabled:
        from .tools.gmail_direct import build_gmail_bundle

        app.state.tools = build_gmail_bundle(
            base=app.state.tools, settings=settings, dedupe=store
        )
        mail_client = app.state.tools.mail
        invoice_sheet_client = getattr(app.state.tools, "invoice_sheet", None)
        logger.info(
            "Using live Gmail adapter (dry_run=%s, draft_mode=%s, read_only=%s).",
            settings.gmail_dry_run,
            settings.gmail_draft_mode,
            settings.gmail_read_only,
        )

    logger.info("Settle %s ready (backend=%s)", __version__, settings.store_backend)
    yield
    if gateway is not None:
        await gateway.aclose()
    if mail_client is not None:
        await mail_client.aclose()
    if invoice_sheet_client is not None and hasattr(invoice_sheet_client, "aclose"):
        await invoice_sheet_client.aclose()
    for run_gateway in list(app.state.run_gateways.values()):
        await run_gateway.aclose()


app = FastAPI(
    title="Settle",
    version=__version__,
    description="Approval-first accounts-receivable agent with an auditable five-stage pipeline.",
    lifespan=lifespan,
)


@app.exception_handler(SettleError)
async def settle_error_handler(_: Request, exc: SettleError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "message": exc.message, "details": exc.details},
    )


@app.exception_handler(Exception)
async def unexpected_error_handler(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "message": "Unexpected server error."},
    )


@app.middleware("http")
async def security_and_load_guard(request: Request, call_next):
    settings: Settings = request.app.state.settings
    path = request.url.path

    if path.startswith("/assets"):
        return await call_next(request)

    tenant = request.headers.get(settings.tenant_header) or settings.default_tenant
    if settings.api_key and request.headers.get("x-api-key") != settings.api_key:
        return JSONResponse(
            status_code=401,
            content={"error": "unauthorized", "message": "Invalid or missing X-API-Key."},
        )

    if path not in PUBLIC_PATHS:
        limiter: RateLimiter = request.app.state.limiter
        if not await limiter.allow(tenant):
            await request.app.state.metrics.incr("rate_limit_rejections")
            return JSONResponse(
                status_code=429,
                content={
                    "error": "rate_limited",
                    "message": "Too many requests for this tenant. Try again shortly.",
                },
            )
    return await call_next(request)


@app.get("/health")
async def health(request: Request) -> dict[str, str]:
    settings: Settings = request.app.state.settings
    mail_port = getattr(request.app.state.tools, "mail", None)
    read_only = getattr(mail_port, "read_only", settings.gmail_read_only)
    if settings.gmail_dry_run:
        mail = "gmail-dry-run"
    elif settings.gmail_enabled:
        if read_only:
            mail = "gmail-read-only"
        else:
            mail = "gmail-drafts" if settings.gmail_draft_mode else "gmail"
    else:
        mail = "mock"
    return {"status": "ok", "version": __version__, "mail": mail}


@app.get("/ready")
async def ready(request: Request) -> dict[str, Any]:
    ok = await request.app.state.store.ping()
    if not ok:
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return {"status": "ready", "store": request.app.state.settings.store_backend}


@app.post("/assistant/ask", response_model=AssistantAnswer)
async def assistant_ask(request: Request, question: AssistantQuestion) -> AssistantAnswer:
    settings: Settings = request.app.state.settings
    from .sheet_commands import parse_sheet_edit

    edit = parse_sheet_edit(question.question)
    sheet = getattr(request.app.state.tools, "invoice_sheet", None)
    if edit is not None and sheet is not None:
        receipt = await sheet.apply_edit(
            invoice=edit.invoice,
            column=edit.column,
            value=edit.value,
            idempotency_key=f"chat:{uuid.uuid4().hex[:12]}",
        )
        if receipt.ok:
            return AssistantAnswer(
                answer=(
                    f"Done — I {edit.spoken} in your Google Sheet. "
                    "Open the InvoiceDates tab to see it."
                ),
                suggestions=[
                    "Show me the invoice dates",
                    "Mark INV-1043 as paid",
                    "What can I change?",
                ],
                source="action",
            )
        return AssistantAnswer(
            answer=(
                f"I could not update the Sheet: {receipt.detail} "
                "Check that the invoice number matches the Sheet."
            ),
            suggestions=["Show me the invoice dates", "What can I change?"],
            source="action",
        )
    return await answer_question(question, settings)


@app.get("/gmail/mode")
async def get_gmail_mode(request: Request) -> dict[str, Any]:
    mail = getattr(request.app.state.tools, "mail", None)
    if not hasattr(mail, "read_only"):
        return {"mode": "mock", "available": False}
    return {
        "mode": "read-only" if mail.read_only else "drafts",
        "available": True,
    }


@app.post("/gmail/mode")
async def set_gmail_mode(request: Request, payload: GmailModeRequest) -> dict[str, Any]:
    mail = getattr(request.app.state.tools, "mail", None)
    if not hasattr(mail, "read_only"):
        raise ValidationError("Real Gmail is not connected on this server.")
    mail.read_only = payload.mode == "read-only"
    logger.info("Gmail mode changed to %s.", payload.mode)
    return {"mode": payload.mode, "available": True}


@app.get("/gmail/invoices")
async def import_gmail_invoices(request: Request) -> dict[str, Any]:
    mail = getattr(request.app.state.tools, "mail", None)
    if not hasattr(mail, "list_invoice_emails"):
        raise ValidationError("Real Gmail is not connected on this server.")
    emails = await mail.list_invoice_emails()
    rows = [
        {
            "invoice": item.get("invoice", ""),
            "client": item.get("from", ""),
            "invoice_date": item.get("invoice_date", ""),
            "due_date": "",
            "status": "Payment pending",
            "next_step": "Review this email in Gmail.",
            "amount": item.get("amount", ""),
            "subject": item.get("subject", ""),
        }
        for item in emails
        if item.get("invoice")
    ]
    sheet = getattr(request.app.state.tools, "invoice_sheet", None)
    written = False
    detail = "Invoice spreadsheet is not configured."
    if sheet is not None:
        receipt = await sheet.append_invoice_rows(
            rows, f"import:{uuid.uuid4().hex[:12]}"
        )
        written = receipt.ok
        detail = receipt.detail
    return {
        "scanned": len(emails),
        "found": len(rows),
        "rows": rows,
        "written": written,
        "detail": detail,
    }


@app.get("/sheets/invoices")
async def list_invoice_dates(request: Request) -> dict[str, Any]:
    sheet = getattr(request.app.state.tools, "invoice_sheet", None)
    if sheet is None:
        return {"rows": [], "configured": False}
    return {"rows": await sheet.read_rows(), "configured": True}


@app.post("/sheets/edit")
async def edit_invoice_date(request: Request, payload: SheetEditRequest) -> dict[str, Any]:
    sheet = getattr(request.app.state.tools, "invoice_sheet", None)
    if sheet is None:
        raise ValidationError("Invoice spreadsheet is not configured on this server.")
    receipt = await sheet.apply_edit(
        invoice=payload.invoice,
        column=payload.column,
        value=payload.value,
        idempotency_key=f"edit:{uuid.uuid4().hex[:12]}",
    )
    return {"ok": receipt.ok, "detail": receipt.detail}


@app.post("/runs", response_model=Run, status_code=201)
async def create_run(request: Request, payload: RunCreate) -> Any:
    tenant = _tenant(request, payload.tenant_id)
    orchestrator: Orchestrator = request.app.state.orchestrator
    settings: Settings = request.app.state.settings
    sheet_id = _google_id(payload.spreadsheet_id, "spreadsheet_id")
    doc_id = _google_id(payload.audit_doc_id, "audit_doc_id")
    folder_id = _google_id(payload.drive_folder_id, "drive_folder_id")
    if not settings.spreadsheet_allowed(sheet_id):
        raise ValidationError("This spreadsheet is not in the deployment allowlist.")
    if sheet_id and not (
        settings.mcp_mode == "workspace" and os.environ.get("SETTLE_MCP_GATEWAY_URL")
    ):
        raise ValidationError("Google Workspace connection is not configured on this server.")

    async def operation() -> Run:
        run = Run(
            id=f"run-{uuid.uuid4().hex[:12]}",
            tenant_id=tenant,
            goal=payload.goal,
            client_filter=payload.clients,
            audit_doc_id=doc_id,
        )
        await request.app.state.store.create(run)
        await request.app.state.metrics.incr("runs_created")

        if payload.fresh:
            tools = build_demo_bundle()
            request.app.state.run_tools[run.id] = tools
        elif (
            sheet_id
            and settings.mcp_mode == "workspace"
            and os.environ.get("SETTLE_MCP_GATEWAY_URL")
        ):
            from .tools.workspace import build_workspace_bundle

            run_settings = settings.model_copy(
                update={
                    "workspace_spreadsheet_id": sheet_id,
                    "workspace_audit_doc_id": doc_id,
                    "workspace_drive_folder_id": folder_id,
                }
            )
            tools, gateway = build_workspace_bundle(
                settings=run_settings, dedupe=request.app.state.store
            )
            if settings.gmail_enabled:
                from .tools.gmail_direct import build_gmail_bundle

                tools = build_gmail_bundle(
                    base=tools, settings=settings, dedupe=request.app.state.store
                )
            request.app.state.run_tools[run.id] = tools
            request.app.state.run_gateways[run.id] = gateway
        else:
            tools = _tools_for(request, run)
        return await orchestrator.plan(run, tools)

    return await _idempotent(request, tenant=tenant, scope="plan", operation=operation)


@app.get("/runs")
async def list_runs(request: Request, limit: int = 50) -> list[Run]:
    tenant = _tenant(request)
    if not 1 <= limit <= 200:
        raise ValidationError("limit must be between 1 and 200.")
    return await request.app.state.store.list(tenant, limit)


@app.get("/runs/{run_id}")
async def get_run(request: Request, run_id: str) -> Run:
    tenant = _tenant(request)
    run = await request.app.state.store.get(tenant, run_id)
    if run is None:
        raise NotFoundError("Run not found.")
    return run


@app.post("/runs/{run_id}/approve", response_model=Run)
async def approve_run(request: Request, run_id: str, payload: ApprovalRequest) -> Any:
    tenant = _tenant(request)
    orchestrator: Orchestrator = request.app.state.orchestrator

    async def operation() -> Run:
        run = await request.app.state.store.get(tenant, run_id)
        if run is None:
            raise NotFoundError("Run not found.")
        completed = await orchestrator.approve(
            tenant_id=tenant,
            run_id=run_id,
            action_ids=payload.action_ids,
            approver=payload.approver,
            tools=_tools_for(request, run),
            note=payload.note,
        )
        await _release_run_tools(request, run_id)
        return completed

    return await _idempotent(
        request, tenant=tenant, scope=f"approve:{run_id}", operation=operation
    )


@app.post("/runs/{run_id}/cancel", response_model=Run)
async def cancel_run(request: Request, run_id: str) -> Run:
    tenant = _tenant(request)
    cancelled = await request.app.state.orchestrator.cancel(
        tenant_id=tenant, run_id=run_id, actor="demo-user"
    )
    await _release_run_tools(request, run_id)
    return cancelled


@app.get("/runs/{run_id}/audit")
async def run_audit(request: Request, run_id: str) -> dict[str, Any]:
    tenant = _tenant(request)
    events = await request.app.state.store.audit(tenant, run_id)
    if not events:
        run = await request.app.state.store.get(tenant, run_id)
        if run is None:
            raise NotFoundError("Run not found.")
    valid, problem = verify_chain(events)
    return {
        "run_id": run_id,
        "events": events,
        "chain_valid": valid,
        "problem": problem,
        "count": len(events),
    }


@app.get("/metrics")
async def metrics(request: Request) -> dict[str, Any]:
    snapshot = await request.app.state.metrics.snapshot()
    return snapshot.model_dump()


@app.post("/evaluation/run")
async def run_evaluation(request: Request) -> dict[str, Any]:
    report = await evaluate(request.app.state.settings)
    return report.model_dump(mode="json")


@app.post("/demo/reset")
async def reset_demo(request: Request) -> dict[str, Any]:
    """Restore sample data after a demo run so the next pitch is clean."""

    request.app.state.tools = build_demo_bundle()
    request.app.state.run_tools.clear()
    return {"status": "reset", "snapshot": request.app.state.tools.snapshot()}


@app.get("/")
async def dashboard() -> FileResponse:
    path = Path(__file__).parent / "web" / "index.html"
    return FileResponse(path)


app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "web"), name="assets")
