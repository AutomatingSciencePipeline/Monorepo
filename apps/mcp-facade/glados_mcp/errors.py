"""Fixed error codes. These are the only error text the agent ever sees (agentic plan 5.4)."""

NOT_LOGGED_IN = "NOT_LOGGED_IN"
AUTH_FAILED = "AUTH_FAILED"
NOT_FOUND = "NOT_FOUND"
INVALID_ARGUMENT = "INVALID_ARGUMENT"
UPSTREAM_ERROR = "UPSTREAM_ERROR"
UNAVAILABLE = "UNAVAILABLE"
CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
DOWNLOAD_CANCELLED = "DOWNLOAD_CANCELLED"
READ_CANCELLED = "READ_CANCELLED"
FILE_CHANGED = "FILE_CHANGED"
# The user can see the experiment but may not change it
NOT_ALLOWED = "NOT_ALLOWED"
# The experiment is in a state that cannot be cancelled
NOT_CANCELLABLE = "NOT_CANCELLABLE"
# The named outbox bundle does not exist
BUNDLE_NOT_FOUND = "BUNDLE_NOT_FOUND"
# The outbox bundle exists but does not have the expected files
BUNDLE_INVALID = "BUNDLE_INVALID"
# A file is above the size limit
TOO_LARGE = "TOO_LARGE"
# The remote audit log is unavailable, so state-changing actions are refused (S-8)
DEGRADED = "DEGRADED"

ALL_CODES = frozenset({
    NOT_LOGGED_IN, AUTH_FAILED, NOT_FOUND, INVALID_ARGUMENT, UPSTREAM_ERROR, UNAVAILABLE,
    NOT_ALLOWED, NOT_CANCELLABLE, BUNDLE_NOT_FOUND, BUNDLE_INVALID, TOO_LARGE, DEGRADED,
    CONFIRMATION_REQUIRED, DOWNLOAD_CANCELLED, READ_CANCELLED, FILE_CHANGED,
})


class FacadeError(Exception):
    """Carries only an error code, never upstream text, so it is safe to surface."""

    def __init__(self, code: str):
        if code not in ALL_CODES:
            code = UPSTREAM_ERROR
        super().__init__(code)
        self.code = code


def error_result(code: str) -> dict:
    return {"ok": False, "error": code if code in ALL_CODES else UPSTREAM_ERROR}
