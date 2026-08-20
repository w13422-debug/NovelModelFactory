from __future__ import annotations

from typing import Any


class TeacherError(Exception):
    """Stable API error raised by the MF-3 teacher control plane."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 409,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        receipt: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable
        self.details = details or {}
        # Private execution evidence for durable local receipts.  API error
        # serialization intentionally exposes only ``details`` and never this
        # potentially large provider body.
        self.receipt = receipt or {}
