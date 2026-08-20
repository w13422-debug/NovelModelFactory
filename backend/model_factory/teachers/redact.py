from __future__ import annotations

import re


MASK = "«redacted»"
_PATTERNS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s'\"]+"),
    re.compile(r"(?i)((?:x-)?api[-_]?key\s*[:=]\s*)[^\s'\"]+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9\-_]{6,}"),
)


def redact(text: str, *secrets: str) -> str:
    """Redact transient provider credentials before an error leaves the adapter."""

    result = str(text or "")
    for secret in secrets:
        if secret:
            result = result.replace(secret, MASK)
    for pattern in _PATTERNS:
        if pattern.groups:
            result = pattern.sub(lambda match: (match.group(1) or "") + MASK, result)
        else:
            result = pattern.sub(MASK, result)
    return result
