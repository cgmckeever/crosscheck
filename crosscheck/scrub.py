"""Secret redaction for fetched text."""

import re

REDACTED = "[REDACTED]"
TRUNCATED = "[TRUNCATED]"

_KEY_BEGIN = r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
_KEY_BLOCK = re.compile(_KEY_BEGIN + r"[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
_KEY_CUT_OFF = re.compile(_KEY_BEGIN + r"[\s\S]*")
# Order matters: the specific `sk-ant-` form goes before the general `sk-` one.
_TOKENS = tuple(
    re.compile(pattern)
    for pattern in (
        r"sk-ant-[A-Za-z0-9_-]{8,}",
        r"sk-[A-Za-z0-9_-]{16,}",
        r"ghp_[A-Za-z0-9]{16,}",
        r"AKIA[0-9A-Z]{16}",
        r"Bearer [A-Za-z0-9._~+/-]{12,}",
    )
)


def scrub(text: str, *, truncated: bool) -> tuple[str, int]:
    """Return the redacted text and the number of replacements made."""
    key_patterns = (_KEY_BLOCK, _KEY_CUT_OFF) if truncated else (_KEY_BLOCK,)
    total = 0
    for pattern in key_patterns + _TOKENS:
        text, count = pattern.subn(REDACTED, text)
        total += count
    return text, total
