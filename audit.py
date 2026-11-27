"""Tamper-evident audit chain.

Each event commits to the previous event's hash. A reader can verify that no
event was inserted, removed or edited. This is the feature that turns "we sent
an email" into evidence an evaluator can check.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .models import AuditEvent, utcnow


def canonical(event: AuditEvent) -> str:
    payload = {
        "seq": event.seq,
        "run_id": event.run_id,
        "tenant_id": event.tenant_id,
        "actor": event.actor,
        "event_type": event.event_type,
        "payload": event.payload,
        "timestamp": event.timestamp.isoformat(),
        "prev_hash": event.prev_hash,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def digest(event: AuditEvent) -> str:
    return hashlib.sha256(canonical(event).encode("utf-8")).hexdigest()


def make_event(
    *,
    seq: int,
    run_id: str,
    tenant_id: str,
    actor: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    prev_hash: str = "0" * 64,
    timestamp: Any = None,
) -> AuditEvent:
    event = AuditEvent(
        seq=seq,
        run_id=run_id,
        tenant_id=tenant_id,
        actor=actor,
        event_type=event_type,
        payload=payload or {},
        timestamp=timestamp or utcnow(),
        prev_hash=prev_hash,
    )
    event.hash = digest(event)
    return event


def verify_chain(events: list[AuditEvent]) -> tuple[bool, str | None]:
    """Return (is_valid, first_problem). Empty chains are valid."""

    previous_hash = "0" * 64
    for index, event in enumerate(events, start=1):
        if event.seq != index:
            return False, f"sequence gap at position {index}"
        if event.prev_hash != previous_hash:
            return False, f"broken link at event {event.seq}"
        if digest(event) != event.hash:
            return False, f"hash mismatch at event {event.seq}"
        previous_hash = event.hash
    return True, None
