"""Domain errors mapped to HTTP responses in ``settle.main``."""


class SettleError(Exception):
    """Base class for expected, user-facing failures."""

    status_code = 400
    code = "settle_error"

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFoundError(SettleError):
    status_code = 404
    code = "not_found"


class ConflictError(SettleError):
    status_code = 409
    code = "conflict"


class ValidationError(SettleError):
    status_code = 422
    code = "validation_error"


class ApprovalRequiredError(SettleError):
    status_code = 403
    code = "approval_required"


class RateLimitedError(SettleError):
    status_code = 429
    code = "rate_limited"


class UnauthorizedError(SettleError):
    status_code = 401
    code = "unauthorized"
