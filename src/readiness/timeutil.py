"""Calendar-day rules.

The calendar day is local to the athlete (default Europe/Brussels). Sleep and
recovery belong to the wake-up date: the local date on which the sleep ended.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

DEFAULT_TZ = ZoneInfo("Europe/Brussels")


def parse_utc(ts: str) -> datetime:
    """Parse an ISO 8601 timestamp that must carry an offset (e.g. ...Z)."""
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without offset: {ts!r}")
    return dt


def local_date(ts: datetime | str, tz: ZoneInfo = DEFAULT_TZ) -> date:
    dt = parse_utc(ts) if isinstance(ts, str) else ts
    if dt.tzinfo is None:
        raise ValueError("naive datetime; attach a timezone first")
    return dt.astimezone(tz).date()


def wake_date(sleep_end: datetime | str, tz: ZoneInfo = DEFAULT_TZ) -> date:
    """Date a sleep (and its recovery) is assigned to: local date of waking."""
    return local_date(sleep_end, tz)
