"""Gear refresh: read the team's Gear tab, read rides with their bike from
intervals.icu, and write the use of every item to the Automated_gear tab.

The Gear tab is only ever read. The register is kept in the local database, so
the dashboard shows gear without calling Google, and a failed read keeps the last
good copy.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from readiness.config import Athlete
from readiness.model.gear import (
    STATUS_STYLE,
    TEAM,
    GearUse,
    gear,
    load_register,
    oldest_needed,
    parse_register,
    store_register,
)
from readiness.storage.db import Database

if TYPE_CHECKING:
    import httpx

    from readiness.config import Settings

log = logging.getLogger(__name__)


@dataclass
class GearRefresh:
    items: int = 0
    rides_read: int = 0
    problems: list[str] = field(default_factory=list)  # in the register: rows left out
    unregistered: list[str] = field(default_factory=list)  # bikes on rides, not in the tab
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
        Column("km since service", "0"),
        Column("Service every (km)", "0"),
        Column("Days since service", "0"),
        Column("Service every (days)", "0"),
        Column("km total", "0"),
        Column("Hours", "0"),
        Column("Rides", "0"),
        Column("Last ride", is_date=True),
        Column("Since", is_date=True),
        Column("Serial"),
        Column("Check"),
    ]


def sheet_rows(uses: list[GearUse], names: dict[str, str]) -> list[list]:
    rows = []
    for u in uses:
        i = u.item
        on_bike = i.is_bike or bool(i.bike)
        icon = STATUS_STYLE[u.status][0]
        rows.append(
            [
                "Team" if i.athlete == TEAM else names.get(i.athlete, i.athlete),
                i.item,
                i.type,
                i.bike,
                f"{icon} {u.status}",
                None if u.used is None else round(u.used * 100),
                round(u.km_since_service) if on_bike else None,
                i.service_km,
                u.days_since_service,
                i.service_days,
                round(u.km) if on_bike else None,
                round(u.hours, 1) if on_bike else None,
                u.rides if on_bike else None,
                u.last_ride,
                i.since,
                i.serial,
                "; ".join(u.notes) or None,
            ]
        )
    return rows


def unregistered_rows(g, names: dict[str, str], as_of) -> list[list]:
    """Bikes seen on rides in the last year but not in the Gear tab: added at the end
    of the table, so the team can register them (by name, or by id if unnamed)."""
    rows = []
    for u in g.unregistered(since=as_of - timedelta(days=365)):
        how = f"name {u.name!r}" if u.name else f"id {u.gear_id!r} (it has no name)"
        rows.append(
            [
                names.get(u.athlete_id, u.athlete_id),
                u.label,
                "bike (on rides)",
                None,
                "⚪ not in Gear tab",
                None,
                None,
                None,
                None,
                None,
                round(u.km),
                None,
                u.rides,
                u.last_ride,
                None,
                None,
                f"add a bike row with Ride name = the {how}",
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
    """Gear tab -> database -> rides -> Automated_gear. Each step that fails is
    reported, and the next still runs on what is there."""
    from readiness.sheets import ServiceAccount, Sheets, read_tab, write_table
    from readiness.sources.intervals import IntervalsApi, IntervalsIngest

    out = GearRefresh()
    client = None
    if settings.gear_sheet and settings.google_service_account_file:
        try:
            client = Sheets(
                ServiceAccount.from_file(settings.google_service_account_file),
                settings.gear_sheet,
                http,
            )
            items, out.problems = parse_register(
                read_tab(client, settings.gear_register_tab), athletes
            )
            store_register(db, items, now)
        except Exception as exc:
            log.exception("reading the Gear tab failed")
            out.errors.append(f"Gear tab: {exc}")
    items = load_register(db)
    out.items = len(items)
    if not items:
        out.sheet_skipped = "no gear register yet"
        return out

    key = settings.intervals_api_key
    if key:
        api = IntervalsApi(key.get_secret_value(), http)
        for a in athletes:
            today = now.astimezone(a.tz).date()
            oldest = oldest_needed(items, a.id, today)
            if not a.intervals_id() or oldest is None:
                continue
            try:
                ing = IntervalsIngest(db, api, a.id, a.intervals_id(), a.tz)
                out.rides_read += ing.sync_gear(oldest)
            except Exception as exc:
                log.exception("rides for %s failed", a.id)
                out.errors.append(f"{a.display_name}: {exc}")

    tz = athletes[0].tz if athletes else None
    g = gear(db, now.astimezone(tz).date())
    names = {a.id: a.display_name for a in athletes}
    today = now.astimezone(tz).date()
    rows = sheet_rows(g.current() if g else [], names)
    if g:
        rows += unregistered_rows(g, names, today)
        out.unregistered = [
            f"{names.get(u.athlete_id, u.athlete_id)}: {u.label} ({u.rides} rides)"
            for u in g.unregistered(since=today - timedelta(days=365))
        ]
    if client is None:
        out.sheet_skipped = "no shared sheet set up in .env"
    elif dry_run:
        out.sheet_rows, out.sheet_skipped = len(rows), "dry run"
    else:
        try:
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
