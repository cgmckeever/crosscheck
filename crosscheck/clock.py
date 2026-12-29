"""Timestamps: strict UTC in, `YYYY-MM-DDTHH:MM:SSZ` out."""

from datetime import datetime, timedelta, timezone

from .errors import CrossCheckError


def parse_now(value: str | None) -> datetime:
    """Parse an ISO8601 UTC timestamp, or return the current time for None."""
    if value is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise CrossCheckError(f"invalid ISO8601 timestamp: {value!r}") from None
    if parsed.utcoffset() is None:
        raise CrossCheckError(f"timestamp needs a timezone (Z or +00:00): {value!r}")
    if parsed.utcoffset() != timedelta(0):
        raise CrossCheckError(f"timestamp must be UTC (Z or +00:00): {value!r}")
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def format_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
