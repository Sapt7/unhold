"""Typed API errors.

Every failure carries a stable machine code so the calling engine (and later the
voice agent) can decide on behaviour without parsing prose. HTTP status is a
transport detail; the code is the contract.
"""
from __future__ import annotations

from typing import Any


class ApiError(Exception):
    status_code = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None,
                 code: str | None = None, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message,
                          "details": self.details}}


class NotFound(ApiError):
    status_code = 404
    code = "NOT_FOUND"


class Conflict(ApiError):
    status_code = 409
    code = "CONFLICT"


class ValidationFailed(ApiError):
    status_code = 422
    code = "VALIDATION_FAILED"


class PolicyDenied(ApiError):
    """A deterministic institutional rule refused the action."""

    status_code = 403
    code = "POLICY_DENIED"


class IllegalState(ApiError):
    """The requested transition is not legal for the current state."""

    status_code = 409
    code = "ILLEGAL_STATE_TRANSITION"


class AuthenticationRequired(ApiError):
    status_code = 401
    code = "AUTHENTICATION_REQUIRED"
