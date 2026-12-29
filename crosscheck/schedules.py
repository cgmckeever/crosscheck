"""Recurring slots."""

from datetime import datetime, timedelta


def next_slot(after: datetime, *, cadence: str, at: str, weekday: int, day: int) -> datetime:
    """Return the first matching UTC slot strictly later than `after`."""
    hour, minute = map(int, at.split(":"))
    slot = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cadence == "monthly":
        slot = slot.replace(day=day)
        if slot <= after:
            # Days stop at 28, so 32 days past any slot is always next month.
            slot = (slot.replace(day=1) + timedelta(days=32)).replace(day=day)
        return slot
    period = timedelta(days=1)
    if cadence == "weekly":
        period = timedelta(days=7)
        slot += timedelta(days=weekday - slot.weekday())
    return slot if slot > after else slot + period
