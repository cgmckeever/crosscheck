"""Clock parsing and formatting utilities (strict timezone-aware UTC ISO-8601)."""

from __future__ import annotations

import os
from datetime import datetime, timezone

from crosscheck.errors import CrossCheckError


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp with an explicit timezone and convert to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise CrossCheckError("Timestamp must be a non-empty ISO-8601 string with timezone.")
    raw = value.strip()
    if "T" not in raw and "t" not in raw and " " not in raw:
        raise CrossCheckError(f"Invalid timestamp '{value}': must include time and timezone.")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise CrossCheckError(f"Invalid ISO-8601 timestamp '{value}': {exc}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise CrossCheckError(f"Naive timestamp '{value}' refused: timezone (e.g. Z or +00:00) is required.")
    return dt.astimezone(timezone.utc)


def format_timestamp(dt: datetime) -> str:
    """Format a timezone-aware datetime as canonical UTC YYYY-MM-DDTHH:MM:SSZ."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise CrossCheckError("Internal error: cannot format naive datetime.")
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_now(cli_now: str | None = None) -> datetime:
    """Resolve current time from --now > CROSSCHECK_NOW > current UTC wall clock."""
    raw = cli_now if cli_now is not None else os.environ.get("CROSSCHECK_NOW")
    if raw is not None:
        return parse_timestamp(raw)
    return datetime.now(timezone.utc).replace(microsecond=0)
