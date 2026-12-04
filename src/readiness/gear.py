"""Gear refresh: each athlete's gear list from intervals.icu and rides with their
bike, into the local database for the dashboard.

intervals.icu counts the use and keeps the reminders; this only reads. Bikes seen
on rides that are not in an athlete's gear list are reported, so they can be added
on the Gear page in intervals.icu.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from readiness.config import Athlete
from readiness.model.gear import gear
from readiness.storage.db import Database

if TYPE_CHECKING:
    import httpx

    from readiness.config import Settings

log = logging.getLogger(__name__)


@dataclass
class GearRefresh:
    items: int = 0
    rides_read: int = 0
    unregistered: list[str] = field(default_factory=list)  # bikes on rides, not in gear
    errors: list[str] = field(default_factory=list)


def refresh(
    settings: Settings,
    db: Database,
    athletes: list[Athlete],
    http: httpx.Client,
    now: datetime,
) -> GearRefresh:
    """intervals.icu gear and rides -> database. An athlete that fails is reported
    and the others still run."""
    from readiness.sources.intervals import IntervalsApi, IntervalsIngest

    out = GearRefresh()
    key = settings.intervals_api_key
    if key:
        api = IntervalsApi(key.get_secret_value(), http)
        for a in athletes:
            if not a.intervals_id():
                continue
            try:
                n, rides = IntervalsIngest(db, api, a.id, a.intervals_id(), a.tz).sync_gear()
                out.items += n
                out.rides_read += rides
            except Exception as exc:
                log.exception("gear for %s failed", a.id)
                out.errors.append(f"{a.display_name}: {exc}")

    tz = athletes[0].tz if athletes else None
    g = gear(db, now.astimezone(tz).date())
    names = {a.id: a.display_name for a in athletes}
    if g is not None:
        out.unregistered = [
            f"{names.get(u.athlete_id, u.athlete_id)}: {u.label} ({u.rides} rides)"
            for u in g.unregistered()
        ]
    return out
