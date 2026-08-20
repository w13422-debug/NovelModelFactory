from __future__ import annotations

from dataclasses import dataclass

_MIB = 1024 * 1024


class ResourceLimitError(ValueError):
    def __init__(self, resource: str, actual: int | float, limit: int | float) -> None:
        self.resource = resource
        self.actual = actual
        self.limit = limit
        super().__init__(f"{resource} exceeds limit: actual={actual}, limit={limit}")


@dataclass(frozen=True, slots=True)
class ImportLimits:
    max_original_bytes: int = 256 * _MIB
    max_zip_entries: int = 10_000
    max_zip_member_bytes: int = 64 * _MIB
    max_zip_total_bytes: int = 512 * _MIB
    max_zip_compression_ratio: float = 200.0

    def __post_init__(self) -> None:
        for name in (
            "max_original_bytes",
            "max_zip_entries",
            "max_zip_member_bytes",
            "max_zip_total_bytes",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_zip_compression_ratio < 1:
            raise ValueError("max_zip_compression_ratio must be at least 1")


DEFAULT_LIMITS = ImportLimits()


def require_original_size(raw: bytes, limits: ImportLimits) -> None:
    if len(raw) > limits.max_original_bytes:
        raise ResourceLimitError("original_bytes", len(raw), limits.max_original_bytes)
