"""Environment-driven configuration.

Every knob has a safe default so the demo runs with zero setup, while the same
process can be tuned for Cloud Run without code changes.
"""

from __future__ import annotations

import os
from functools import lru_cache

from pydantic import BaseModel, Field


class Settings(BaseModel):
    tenant_header: str = "x-tenant-id"
    default_tenant: str = "demo"

    # Optional shared secret. When set, every request must send X-API-Key.
    api_key: str | None = None

    # Concurrency and protection. Tuned for tens-to-hundreds of simultaneous
    # users on a single small Cloud Run instance.
    max_concurrent_actions: int = Field(default=16, ge=1, le=256)
    rate_limit_per_minute: int = Field(default=180, ge=1)
    stage_timeout_seconds: float = Field(default=15.0, gt=0)

    # Behavioural policy.
    nudge_days_late: int = Field(default=1, ge=0)
    firm_days_late: int = Field(default=14, ge=1)
    firm_days_late_unreliable: int = Field(default=7, ge=1)
    escalation_reminders: int = Field(default=2, ge=1)
    business_hour_start: int = Field(default=9, ge=0, le=23)
    business_hour_end: int = Field(default=17, ge=1, le=24)

    # Storage backend: "memory" (demo) or "firestore" (production).
    store_backend: str = "memory"
    firestore_project: str | None = None

    # MCP tool gateway: "generic" (custom tool names) or "workspace"
    # (quinnjr/google-mcp - Sheets, Drive, Gmail, Calendar, Docs).
    mcp_mode: str = "generic"
    workspace_spreadsheet_id: str | None = None
    workspace_clients_range: str = "Clients!A1:J"
    workspace_invoices_range: str = "Invoices!A1:J"
    workspace_payments_range: str = "Payments!A1:D"
    workspace_log_range: str = "SettleLog!A1:F"
    workspace_drive_folder_id: str | None = None
    workspace_calendar_id: str = "primary"
    workspace_audit_doc_id: str | None = None
    # Comma-separated allowlist. When set, only these spreadsheet ids may be
    # supplied by API callers, which prevents a public demo from being pointed
    # at arbitrary sheets the connected Google account can access.
    workspace_allowed_spreadsheets: str | None = None

    # Optional Gmail-only live mode. Uses the same ports, so Sheets/Drive/
    # Calendar can stay in demo mode while email really sends.
    gmail_enabled: bool = False
    gmail_credentials_path: str = "credentials.json"
    gmail_token_path: str = "gmail_token.json"
    gmail_dry_run: bool = False
    # Safe default for live testing: create drafts only. Settle never calls the
    # Gmail send endpoint while this is enabled; the human presses Send.
    gmail_draft_mode: bool = False
    # Demo clients use reserved .example addresses. Set this to your own email
    # to route every live test send to one safe inbox.
    gmail_test_recipient: str | None = None

    # Google Doc used for the human-readable payment report. The same OAuth
    # token as Gmail is reused; the consent screen must allow Docs access.
    google_doc_id: str | None = None
    # Google Sheet used for the human-reviewed invoice date list.
    google_sheet_id: str | None = None
    # Start Settle in Gmail read-only mode (no drafts are created).
    gmail_read_only: bool = False

    def spreadsheet_allowed(self, spreadsheet_id: str | None) -> bool:
        if not spreadsheet_id:
            return True
        if not self.workspace_allowed_spreadsheets:
            return True
        allowed = {
            item.strip()
            for item in self.workspace_allowed_spreadsheets.split(",")
            if item.strip()
        }
        return spreadsheet_id in allowed

    # Optional Gemini enrichment of policy rationales. Without a key Settle
    # runs fully deterministically, which is what evaluation relies on.
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-2.0-flash"
    # Built-in assistant answers instantly from fixed guidance by default.
    # When true and a Gemini key is set, it rephrases answers conversationally.
    assistant_ai_enabled: bool = True
    assistant_timeout_seconds: float = Field(default=4.0, gt=0, le=30)

    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        prefixes = ("SETTLE_",)
        known = {name.upper(): name for name in cls.model_fields}
        values: dict[str, object] = {}
        for prefix in prefixes:
            for env_key, value in os.environ.items():
                if not env_key.startswith(prefix):
                    continue
                field_key = known.get(env_key[len(prefix) :])
                if field_key is None:
                    continue
                field = cls.model_fields[field_key]
                if field.annotation is bool or str(field.annotation).startswith("typing.Union[bool"):
                    values[field_key] = value.strip().lower() in {"1", "true", "yes", "on"}
                elif field.annotation is int:
                    try:
                        values[field_key] = int(value)
                    except ValueError:
                        continue
                elif field.annotation is float:
                    try:
                        values[field_key] = float(value)
                    except ValueError:
                        continue
                else:
                    values[field_key] = value or None
        return cls(**values)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
