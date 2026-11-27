"""Deterministic, explainable collection policy.

This is the "brain" that makes Settle more than a reminder cron: the same goal
produces a different, justified action for every client. It is a pure function
layer, so evaluators can inspect exactly why an action was chosen and replay it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Settings
from .models import (
    ActionKind,
    Channel,
    ClientProfile,
    Invoice,
    RiskLevel,
)


@dataclass(frozen=True)
class Decision:
    kind: ActionKind
    risk: RiskLevel
    rationale: list[str]
    evidence: dict[str, object]
    channel: Channel = Channel.EMAIL
    send_after: datetime | None = None


@dataclass(frozen=True)
class PolicyConfig:
    nudge_days_late: int = 1
    firm_days_late: int = 14
    firm_days_late_unreliable: int = 7
    escalation_reminders: int = 2
    business_hour_start: int = 9
    business_hour_end: int = 17

    @classmethod
    def from_settings(cls, settings: Settings) -> "PolicyConfig":
        return cls(
            nudge_days_late=settings.nudge_days_late,
            firm_days_late=settings.firm_days_late,
            firm_days_late_unreliable=settings.firm_days_late_unreliable,
            escalation_reminders=settings.escalation_reminders,
            business_hour_start=settings.business_hour_start,
            business_hour_end=settings.business_hour_end,
        )


def _zone(name: str):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return timezone.utc


def next_business_time(
    now: datetime,
    tz_name: str,
    start_hour: int,
    end_hour: int,
) -> datetime | None:
    """Return UTC time to send at, or None when sending now is acceptable.

    Protects clients from 2am "friendly nudges" - a small but very real
    differentiator when an agent is allowed to act on your behalf.
    """

    local = now.astimezone(_zone(tz_name))
    if local.weekday() < 5 and start_hour <= local.hour < end_hour:
        return None

    candidate = local
    if local.hour >= end_hour:
        candidate = (local + timedelta(days=1)).replace(
            hour=start_hour, minute=0, second=0, microsecond=0
        )
    elif local.hour < start_hour:
        candidate = local.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    else:  # weekend
        days_until_monday = (7 - local.weekday()) % 7 or 7
        candidate = (local + timedelta(days=days_until_monday)).replace(
            hour=start_hour, minute=0, second=0, microsecond=0
        )
    return candidate.astimezone(timezone.utc)


def decide(
    invoice: Invoice,
    client: ClientProfile,
    *,
    now: datetime,
    config: PolicyConfig,
) -> Decision:
    """Pick exactly one action and explain it with client-specific evidence."""

    days_late = max(0, (now.date() - invoice.due_at).days)
    unreliable = client.payment_score < 0.6
    evidence: dict[str, object] = {
        "days_late": days_late,
        "payment_score": round(client.payment_score, 2),
        "reminders_sent": client.reminders_sent,
        "ignored_reminders": client.ignored_reminders,
        "invoice_status": invoice.status,
        "recovered_from_drive": invoice.recovered_from_drive,
    }
    rationale: list[str] = []

    if client.suppressed:
        return Decision(
            ActionKind.NONE,
            RiskLevel.LOW,
            ["Client is on the suppression list; Settle never contacts them."],
            evidence,
        )
    if invoice.status == "paid":
        return Decision(
            ActionKind.NONE,
            RiskLevel.LOW,
            ["Payment already reconciled; no follow-up needed."],
            evidence,
        )
    if days_late == 0:
        return Decision(
            ActionKind.NONE,
            RiskLevel.LOW,
            ["Invoice is not overdue yet."],
            evidence,
        )

    if invoice.recovered_from_drive:
        rationale.append(
            "Invoice was missing from the sheet; recovered from Drive before deciding."
        )

    if client.ignored_reminders >= config.escalation_reminders:
        rationale.append(
            f"{client.ignored_reminders} reminders were ignored - escalating to a call "
            "instead of sending another email."
        )
        kind, risk, channel = ActionKind.SCHEDULE_CALL, RiskLevel.HIGH, Channel.CALENDAR
    elif days_late >= config.firm_days_late:
        rationale.append(
            f"{days_late} days overdue - a firm reminder with a clear deadline is warranted."
        )
        kind, risk, channel = ActionKind.FIRM_REMINDER, RiskLevel.MEDIUM, Channel.EMAIL
    elif unreliable and days_late >= config.firm_days_late_unreliable:
        rationale.append(
            f"Payment history is weak (score {client.payment_score:.2f}) and the invoice is "
            f"{days_late} days late - being direct now avoids a longer delay."
        )
        kind, risk, channel = ActionKind.FIRM_REMINDER, RiskLevel.MEDIUM, Channel.EMAIL
    else:
        rationale.append(
            f"Only {days_late} day(s) late and payment history is good - a light, "
            "friendly nudge protects the relationship."
        )
        kind, risk, channel = ActionKind.NUDGE, RiskLevel.LOW, Channel.EMAIL

    return Decision(
        kind=kind,
        risk=risk,
        rationale=rationale,
        evidence=evidence,
        channel=channel,
        send_after=next_business_time(
            now,
            client.timezone,
            config.business_hour_start,
            config.business_hour_end,
        ),
    )


def draft_message(
    decision: Decision,
    invoice: Invoice,
    client: ClientProfile,
    *,
    now: datetime,
) -> tuple[str, str]:
    """Generate the actual outreach copy. Plain text keeps it auditable."""

    amount = f"{invoice.currency} {invoice.amount:,.2f}"
    first_name = client.name.split()[0]
    due = invoice.due_at.isoformat()

    if decision.kind is ActionKind.SCHEDULE_CALL:
        subject = f"Quick call to close out invoice {invoice.number}"
        body = (
            f"Hi {first_name},\n\n"
            f"I've followed up a couple of times on invoice {invoice.number} ({amount}, "
            f"due {due}) and haven't heard back. Rather than keep emailing, I've set aside "
            "15 minutes so we can sort out payment together.\n\n"
            "If it's already paid, just reply 'paid' and I'll close this out.\n\n"
            "Thanks,\nSettle (on behalf of your freelancer)"
        )
    elif decision.kind is ActionKind.FIRM_REMINDER:
        deadline = (now.date() + timedelta(days=5)).isoformat()
        subject = f"Action needed: invoice {invoice.number} is overdue"
        body = (
            f"Hi {first_name},\n\n"
            f"Invoice {invoice.number} for {amount} was due on {due} and is now "
            f"{decision.evidence.get('days_late')} days overdue.\n\n"
            f"Could you confirm payment or send a remittance advice by {deadline}? "
            "If payment is already in flight, a quick reply is enough and I'll stop "
            "following up.\n\n"
            "Thanks,\nSettle (on behalf of your freelancer)"
        )
    else:
        subject = f"Friendly nudge: invoice {invoice.number}"
        body = (
            f"Hi {first_name},\n\n"
            f"Hope you're well. Just a gentle reminder that invoice {invoice.number} "
            f"for {amount} was due on {due}.\n\n"
            "If it's already sorted, ignore this note - if not, a payment link or a quick "
            "update on timing would be perfect.\n\n"
            "Thanks,\nSettle (on behalf of your freelancer)"
        )
    return subject, body
