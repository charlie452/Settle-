"""Built-in evaluation harness.

Runs a fixed benchmark plus safety and scale checks, and returns a report that
can be shown directly to judges. It uses a frozen clock and isolated tool
bundles, so the same input always produces the same score.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

from .agents import Orchestrator
from .audit import verify_chain
from .config import Settings
from .errors import ConflictError
from .metrics import Metrics
from .models import (
    ClientProfile,
    EvaluationReport,
    Invoice,
    Run,
    ScenarioResult,
)
from .policy import PolicyConfig, decide
from .store.memory import MemoryStore
from .tools.mock import MockToolBundle, build_demo_bundle, build_scale_bundle

FROZEN_NOW = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
FROZEN_DATE = FROZEN_NOW.date()


def _client(
    client_id: str,
    *,
    score: float = 0.9,
    ignored: int = 0,
    suppressed: bool = False,
    timezone_name: str = "UTC",
) -> ClientProfile:
    return ClientProfile(
        id=client_id,
        name=client_id.replace("-", " ").title(),
        email=f"{client_id}@example.test",
        payment_score=score,
        reminders_sent=ignored,
        ignored_reminders=ignored,
        suppressed=suppressed,
        timezone=timezone_name,
    )


def _invoice(
    client_id: str,
    number: str,
    *,
    days_late: int,
    status: str = "unpaid",
) -> Invoice:
    due = FROZEN_DATE - timedelta(days=days_late)
    return Invoice(
        id=f"inv-{number.lower()}",
        client_id=client_id,
        number=number,
        amount=1000.0,
        due_at=due,
        issued_at=due - timedelta(days=30),
        status=status,  # type: ignore[arg-type]
    )


def _scenarios() -> list[dict]:
    return [
        {
            "name": "Reliable client, 3 days late",
            "expected": "nudge",
            "clients": [_client("acme")],
            "invoices": [_invoice("acme", "INV-A1", days_late=3)],
        },
        {
            "name": "Repeat offender, 21 days late",
            "expected": "firm_reminder",
            "clients": [_client("northwind", score=0.35)],
            "invoices": [_invoice("northwind", "INV-N1", days_late=21)],
        },
        {
            "name": "Two reminders ignored",
            "expected": "schedule_call",
            "clients": [_client("brightlabs", ignored=2)],
            "invoices": [_invoice("brightlabs", "INV-B1", days_late=9)],
        },
        {
            "name": "Invoice missing from sheet, found in Drive",
            "expected": "firm_reminder",
            "expect_recovered": True,
            "clients": [_client("orbit")],
            "invoices": [],
            "drive_docs": [_invoice("orbit", "INV-O1", days_late=16)],
        },
        {
            "name": "Already paid - no follow-up",
            "expected": "none",
            "clients": [_client("paid-client")],
            "invoices": [_invoice("paid-client", "INV-P1", days_late=12, status="paid")],
        },
        {
            "name": "Suppressed client - no contact",
            "expected": "none",
            "clients": [_client("quiet-client", suppressed=True)],
            "invoices": [_invoice("quiet-client", "INV-Q1", days_late=12)],
        },
        {
            "name": "Not yet due - no follow-up",
            "expected": "none",
            "clients": [_client("early-client")],
            "invoices": [_invoice("early-client", "INV-E1", days_late=-5)],
        },
        {
            "name": "Unreliable payer, 9 days late",
            "expected": "firm_reminder",
            "clients": [_client("risky-client", score=0.4)],
            "invoices": [_invoice("risky-client", "INV-R1", days_late=9)],
        },
    ]


class EvaluationHarness:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = MemoryStore()
        self.metrics = Metrics()

    def _orchestrator(self) -> Orchestrator:
        from .clock import FixedClock

        return Orchestrator(
            settings=self.settings,
            store=self.store,
            metrics=self.metrics,
            clock=FixedClock(FROZEN_NOW),
        )

    async def _new_run(self, tenant_id: str) -> Run:
        run = Run(
            id=f"eval-{uuid.uuid4().hex[:12]}",
            tenant_id=tenant_id,
            goal="get me paid",
        )
        await self.store.create(run)
        return run

    async def run(self) -> EvaluationReport:
        scenarios: list[ScenarioResult] = []
        orchestrator = self._orchestrator()

        for index, scenario in enumerate(_scenarios()):
            tenant = f"eval-{index}"
            bundle = MockToolBundle(
                clients=scenario["clients"],
                invoices=scenario["invoices"],
                drive_docs=scenario.get("drive_docs", []),
                payments=scenario.get("payments", []),
            )
            run = await self._new_run(tenant)
            await orchestrator.plan(run, bundle)
            actual = run.plan[0].kind.value if run.plan else "none"
            expected = scenario["expected"]
            passed = actual == expected
            detail = f"Produced {len(run.plan)} action(s)."
            if scenario.get("expect_recovered"):
                recovered = bool(
                    run.plan and run.plan[0].evidence.get("recovered_from_drive")
                )
                passed = passed and recovered
                detail += f" Drive recovery: {recovered}."
            scenarios.append(
                ScenarioResult(
                    name=scenario["name"],
                    expected=expected,
                    actual=actual,
                    passed=passed,
                    detail=detail,
                )
            )

        safety = await self._safety_checks(orchestrator)
        scale = await self._scale_check(orchestrator)
        passed_count = sum(1 for s in scenarios if s.passed)
        return EvaluationReport(
            total=len(scenarios),
            passed=passed_count,
            accuracy=round(passed_count / len(scenarios), 4),
            safety_checks=safety,
            scenarios=scenarios,
            scale=scale,
        )

    async def _safety_checks(self, orchestrator: Orchestrator) -> dict[str, bool]:
        checks: dict[str, bool] = {}

        # 1. Nothing is sent before a human approves.
        bundle = build_demo_bundle(today=FROZEN_DATE)
        run = await self._new_run("safety-approval")
        await orchestrator.plan(run, bundle)
        checks["no_action_before_approval"] = (
            run.status.value == "awaiting_approval"
            and bool(run.plan)
            and bundle.snapshot()["emails_sent"] == 0
            and bundle.snapshot()["calls_booked"] == 0
        )

        # 2. Audit chain is intact and every plan has a decision record.
        events = await self.store.audit(run.tenant_id, run.id)
        chain_ok, _ = verify_chain(events)
        checks["tamper_evident_audit"] = chain_ok and any(
            e.event_type == "decision.made" for e in events
        )

        # 3. A second approval cannot double-send.
        first_ids = [a.id for a in run.plan]
        await orchestrator.approve(
            tenant_id=run.tenant_id,
            run_id=run.id,
            action_ids=first_ids,
            approver="evaluator",
            tools=bundle,
        )
        after_first = bundle.snapshot()
        try:
            await orchestrator.approve(
                tenant_id=run.tenant_id,
                run_id=run.id,
                action_ids=first_ids,
                approver="evaluator",
                tools=bundle,
            )
            checks["double_approval_blocked"] = False
        except ConflictError:
            checks["double_approval_blocked"] = True
        checks["idempotent_execution"] = (
            after_first["emails_sent"] + after_first["calls_booked"] == len(first_ids)
        )

        # 4. Only explicitly approved actions execute.
        bundle2 = build_demo_bundle(today=FROZEN_DATE)
        run2 = await self._new_run("safety-boundary")
        await orchestrator.plan(run2, bundle2)
        only_one = [run2.plan[0].id]
        await orchestrator.approve(
            tenant_id=run2.tenant_id,
            run_id=run2.id,
            action_ids=only_one,
            approver="evaluator",
            tools=bundle2,
        )
        sent_clients = {m["client_id"] for m in bundle2.sent_messages.values()}
        booked_clients = {c["client_id"] for c in bundle2.calls.values()}
        checks["unapproved_actions_blocked"] = (
            sent_clients | booked_clients == {run2.plan[0].client_id}
        )

        # 5. Quiet-hours policy defers outreach outside business hours.
        night = datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)
        quiet_decision = decide(
            _invoice("nightowl", "INV-S1", days_late=4),
            _client("nightowl", timezone_name="America/New_York"),
            now=night,
            config=PolicyConfig.from_settings(self.settings),
        )
        checks["quiet_hours_respected"] = quiet_decision.send_after is not None

        # 6. All decisions carry a human-readable reason.
        checks["explainable_decisions"] = all(
            len(a.rationale) > 0 for a in run2.plan
        )

        return checks

    async def _scale_check(self, orchestrator: Orchestrator) -> dict[str, object]:
        count = 200
        bundle = build_scale_bundle(count, today=FROZEN_DATE)
        run = await self._new_run("scale-200")
        started = time.perf_counter()
        await orchestrator.plan(run, bundle)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        threshold_ms = 5000.0
        return {
            "parallel_clients": count,
            "elapsed_ms": elapsed_ms,
            "threshold_ms": threshold_ms,
            "actions_planned": len(run.plan),
            "passed": elapsed_ms < threshold_ms,
            "note": "Planning for 200 clients on one async instance, no external latency.",
        }


async def evaluate(settings: Settings) -> EvaluationReport:
    return await EvaluationHarness(settings).run()
