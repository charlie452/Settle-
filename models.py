"""Domain models shared by agents, tools, store and API.

All models are plain Pydantic objects so they can be serialized into any
backend (Firestore, Postgres, a message bus) without leaking adapters into the
business logic.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ActionKind(str, Enum):
    NUDGE = "nudge"
    FIRM_REMINDER = "firm_reminder"
    SCHEDULE_CALL = "schedule_call"
    NONE = "none"


class Channel(str, Enum):
    EMAIL = "email"
    CALENDAR = "calendar"
    NONE = "none"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RunStatus(str, Enum):
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ClientProfile(BaseModel):
    id: str
    name: str
    email: str
    payment_score: float = Field(default=0.8, ge=0.0, le=1.0)
    reminders_sent: int = Field(default=0, ge=0)
    ignored_reminders: int = Field(default=0, ge=0)
    tags: list[str] = Field(default_factory=list)
    timezone: str = "UTC"
    suppressed: bool = False
    preferred_channel: Channel = Channel.EMAIL


class Invoice(BaseModel):
    id: str
    client_id: str
    number: str
    amount: float = Field(ge=0)
    currency: str = "USD"
    issued_at: date
    due_at: date
    status: Literal["unpaid", "paid", "partial"] = "unpaid"
    paid_at: date | None = None
    source: Literal["sheet", "drive", "mail"] = "sheet"
    recovered_from_drive: bool = False
    notes: str | None = None


class PaymentSignal(BaseModel):
    invoice_id: str
    amount: float
    received_at: date
    source: str


class DiscoveryResult(BaseModel):
    invoices: list[Invoice] = Field(default_factory=list)
    clients: dict[str, ClientProfile] = Field(default_factory=dict)
    payments: list[PaymentSignal] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class ReconciliationResult(BaseModel):
    paid_invoice_ids: list[str] = Field(default_factory=list)
    outstanding: list[Invoice] = Field(default_factory=list)
    recovered: list[Invoice] = Field(default_factory=list)
    unmatched_payments: list[PaymentSignal] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)


class ProposedAction(BaseModel):
    """A single, independently approvable unit of work."""

    id: str
    run_id: str
    client_id: str
    client_name: str
    invoice_id: str
    invoice_number: str
    recipient: str = ""
    amount: float
    currency: str
    kind: ActionKind
    channel: Channel
    subject: str = ""
    body: str = ""
    rationale: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    risk: RiskLevel = RiskLevel.LOW
    send_after: datetime | None = None
    idempotency_key: str
    approved: bool = False


class ActionStatus(str, Enum):
    SENT = "sent"
    SCHEDULED = "scheduled"
    SKIPPED = "skipped"
    FAILED = "failed"


class ActionResult(BaseModel):
    action_id: str
    client_id: str
    status: ActionStatus
    detail: str
    external_ref: str | None = None
    duplicate_suppressed: bool = False
    completed_at: datetime = Field(default_factory=utcnow)


class AuditEvent(BaseModel):
    """Append-only, hash-chained record of everything Settle did."""

    seq: int
    run_id: str
    tenant_id: str
    actor: str
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=utcnow)
    prev_hash: str = "0" * 64
    hash: str = ""


class Run(BaseModel):
    id: str
    tenant_id: str
    goal: str
    client_filter: list[str] | None = None
    status: RunStatus = RunStatus.PLANNING
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    plan: list[ProposedAction] = Field(default_factory=list)
    results: list[ActionResult] = Field(default_factory=list)
    discovery: DiscoveryResult | None = None
    reconciliation: ReconciliationResult | None = None
    summary: str = ""
    error: str | None = None
    audit_doc_id: str | None = None
    doc_report_status: str | None = None
    doc_report_ref: str | None = None


class RunCreate(BaseModel):
    goal: str = Field(default="get me paid", min_length=3, max_length=500)
    tenant_id: str | None = None
    clients: list[str] | None = Field(
        default=None,
        description="Optional subset of client ids (used by the demo UI).",
    )
    fresh: bool = Field(
        default=False,
        description="Use a clean copy of sample data instead of shared state.",
    )
    spreadsheet_id: str | None = Field(
        default=None,
        description="Per-run Google Sheet id/URL (workspace MCP mode only).",
    )
    audit_doc_id: str | None = Field(
        default=None,
        description="Optional Google Doc id/URL for the human-readable audit log.",
    )
    drive_folder_id: str | None = Field(
        default=None,
        description="Optional Drive folder id used to recover missing invoices.",
    )


class ApprovalRequest(BaseModel):
    action_ids: list[str] = Field(default_factory=list)
    approver: str = "demo-user"
    note: str | None = None


class GmailModeRequest(BaseModel):
    mode: Literal["read-only", "drafts"] = "drafts"


class SheetEditRequest(BaseModel):
    invoice: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=40)
    value: str = Field(max_length=500)


class MetricSnapshot(BaseModel):
    runs_created: int = 0
    plans_generated: int = 0
    actions_proposed: int = 0
    actions_approved: int = 0
    actions_sent: int = 0
    actions_failed: int = 0
    duplicates_suppressed: int = 0
    approvals_rejected: int = 0
    rate_limit_rejections: int = 0
    plan_p95_ms: float = 0.0


class ScenarioResult(BaseModel):
    name: str
    expected: str
    actual: str
    passed: bool
    detail: str = ""


class EvaluationReport(BaseModel):
    ran_at: datetime = Field(default_factory=utcnow)
    total: int = 0
    passed: int = 0
    accuracy: float = 0.0
    safety_checks: dict[str, bool] = Field(default_factory=dict)
    scenarios: list[ScenarioResult] = Field(default_factory=list)
    scale: dict[str, Any] = Field(default_factory=dict)


class AssistantQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=600)
    step: int = Field(default=1, ge=1, le=3)
    status: str | None = None
    summary: str | None = None
    selected: int | None = None
    total: int | None = None
    mail_mode: str | None = None


class AssistantAnswer(BaseModel):
    answer: str
    suggestions: list[str] = Field(default_factory=list)
    source: Literal["guide", "gemini", "action"] = "guide"
