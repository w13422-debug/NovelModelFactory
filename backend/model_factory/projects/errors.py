from __future__ import annotations

from typing import Any


class Mf1DataError(RuntimeError):
    """Stable project/source/partition error shared by the MF-1 data layer."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 409,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}

\n