"""Gear refresh: each athlete's gear list from intervals.icu, rides with their bike,
and the Automated_gear tab of the shared sheet.

intervals.icu counts the use and keeps the reminders; this only reads. Bikes seen
on rides that are not in an athlete's gear list are added at the end of the tab,
so they can be added on the Gear page in intervals.icu.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from readiness.config import Athlete
from readiness.model.gear import STATUS_STYLE, Gear, gear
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
    sheet_rows: int | None = None
    sheet_skipped: str | None = None
    errors: list[str] = field(default_factory=list)


def sheet_columns():
    from readiness.sheets import Column

    return [
        Column("Athlete"),
        Column("Item"),
        Column("Type"),
        Column("Bike"),
        Column("Status"),
        Column("Used (%)", "0"),
        Column("Reminder"),
        Column("km", "0"),
        Column("Hours", "0"),
        Column("Rides", "0"),
        Column("Since", is_date=True),
        Column("Check"),
    ]


def sheet_rows(g: Gear, names: dict[str, str]) -> list[list]:
    rows = []
    for i in g.current():
        status = i.status(g.as_of)
        used = i.used(g.as_of)
        w = i.worst(g.as_of)
        rows.append(
            [
                names.get(i.athlete_id, i.athlete_id),
                i.name,
                i.type,
                i.bike,
                f"{STATUS_STYLE[status][0]} {status}",
                None if used is None else round(used * 100),
                w.text if w else None,
                round(i.km),
                round(i.hours, 1),
                i.rides,
                i.purchased,
                None,
            ]
        )
    for u in g.unregistered():
        how = f"named {u.name!r}" if u.name else f"id {u.gear_id}, no name"
        rows.append(
            [
                names.get(u.athlete_id, u.athlete_id),
                u.label,
                "Bike (on rides)",
                None,
                "⚪ not in intervals.icu gear",
                None,
                None,
                round(u.km),
                None,
                u.rides,
                None,
                f"{u.rides} rides in the last year on a bike ({how}) that is not on the "
                "athlete's Gear page in intervals.icu",
            ]
        )
    return rows


def refresh(
    settings: Settings,
    db: Database,
    athletes: list[Athlete],
    http: httpx.Client,
    now: datetime,
    dry_run: bool = False,
) -> GearRefresh:
    """intervals.icu gear and rides -> database -> Automated_gear. Each step that
    fails is reported and the next still runs."""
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
    if g is None:
        out.sheet_skipped = "no gear and no rides with a bike yet"
        return out
    out.unregistered = [
        f"{names.get(u.athlete_id, u.athlete_id)}: {u.label} ({u.rides} rides)"
        for u in g.unregistered()
    ]
    rows = sheet_rows(g, names)
    if not (settings.gear_sheet and settings.google_service_account_file):
        out.sheet_skipped = "no shared sheet set up in .env"
    elif dry_run:
        out.sheet_rows, out.sheet_skipped = len(rows), "dry run"
    else:
        from readiness.sheets import ServiceAccount, Sheets, write_table

        try:
            client = Sheets(
                ServiceAccount.from_file(settings.google_service_account_file),
                settings.gear_sheet,
                http,
            )
            out.sheet_rows = write_table(
                client,
                settings.gear_sheet_tab,
                sheet_columns(),
                rows,
                note=f"Updated {now.astimezone(tz):%Y-%m-%d %H:%M} by morning-readiness",
            )
        except Exception as exc:
            log.exception("writing the gear tab failed")
            out.errors.append(f"Automated_gear: {exc}")
    return out
