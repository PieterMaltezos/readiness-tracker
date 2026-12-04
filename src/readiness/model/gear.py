"""Gear, as each athlete keeps it in intervals.icu (Gear page).

intervals.icu does the counting: every activity gets one gear item (a bike, from
Garmin/Strava or the gear's activity filters), components attached to that bike
count its rides, and reminders ("replace chain every 3000 km", "service every 365
days") track what is used. This module only reads that and ranks it.

Kit per ride: the bike is the ride's own gear. Wheels and tyres are the ones
attached to that bike now; when a bike has exactly one of a kind, that one is
shown, with several it is shown as "?" (intervals.icu keeps no per-ride record of
which component was used).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from readiness.storage.db import Database

DUE_SOON = 0.9  # share of a reminder from which an item is "due soon"
WHEELS = {"Wheel", "Wheelset"}
TYRES = {"Tyre", "Tube"}
NOT_BIKES = ("g",)  # Strava ids for shoes start with g
UNKNOWN_DAYS = 365  # bikes on rides this recent, missing from the gear list, are listed


@dataclass
class Reminder:
    name: str | None
    km: float | None = None  # limits (None or 0: not used)
    hours: float | None = None
    rides: int | None = None
    days: int | None = None
    km_used: float | None = None
    hours_used: float | None = None
    rides_used: int | None = None
    days_used: int | None = None
    snoozed_until: date | None = None

    def parts(self) -> list[tuple[float, str]]:
        """(share used, '2,450 of 3,000 km') per limit that is set."""
        out = []
        for limit, used, unit in (
            (self.km, self.km_used, "km"),
            (self.hours, self.hours_used, "h"),
            (self.rides, self.rides_used, "rides"),
            (self.days, self.days_used, "days"),
        ):
            if limit and used is not None:
                out.append((used / limit, f"{used:,.0f} of {limit:,.0f} {unit}"))
        return out

    @property
    def used(self) -> float | None:
        p = self.parts()
        return max(s for s, _ in p) if p else None

    @property
    def text(self) -> str:
        p = self.parts()
        detail = max(p)[1] if p else "no limit set"
        return f"{self.name}: {detail}" if self.name else detail

    def snoozed(self, as_of: date) -> bool:
        return self.snoozed_until is not None and self.snoozed_until > as_of


@dataclass
class GearItem:
    athlete_id: str
    gear_id: str
    type: str
    name: str
    component: bool = False
    bike: str | None = None  # name of the bike it is attached to
    km: float = 0.0
    hours: float = 0.0
    rides: int = 0
    purchased: date | None = None
    retired: date | None = None
    reminders: list[Reminder] = field(default_factory=list)

    @property
    def is_bike(self) -> bool:
        return self.type == "Bike"

    def active(self, as_of: date) -> bool:
        return self.retired is None or self.retired > as_of

    def worst(self, as_of: date) -> Reminder | None:
        live = [r for r in self.reminders if r.used is not None and not r.snoozed(as_of)]
        return max(live, key=lambda r: r.used) if live else None

    def used(self, as_of: date) -> float | None:
        w = self.worst(as_of)
        return None if w is None else w.used

    def status(self, as_of: date) -> str:
        u = self.used(as_of)
        if u is None:
            return "snoozed" if any(r.snoozed(as_of) for r in self.reminders) else "no reminder"
        return "overdue" if u >= 1 else "due soon" if u >= DUE_SOON else "ok"


STATUS_STYLE = {  # status: (icon, sort order)
    "overdue": ("🔴", 0),
    "due soon": ("🟠", 1),
    "ok": ("🟢", 2),
    "snoozed": ("💤", 3),
    "no reminder": ("⚪", 4),
}


@dataclass
class Kit:
    bike: str | None = None
    wheels: str | None = None  # "?" = several attached
    tyres: str | None = None


@dataclass
class UnknownBike:
    """A bike on rides that is not in the athlete's intervals.icu gear list."""

    athlete_id: str
    gear_id: str
    name: str | None
    rides: int = 0
    km: float = 0.0
    last_ride: date | None = None

    @property
    def label(self) -> str:
        return self.name or self.gear_id


class Gear:
    def __init__(
        self, items: list[GearItem], rides: list[dict], bike_names: dict, as_of: date
    ) -> None:
        self.items, self.as_of = items, as_of
        self.by_id = {(i.athlete_id, i.gear_id): i for i in items}
        self.unknown: dict[tuple[str, str], UnknownBike] = {}
        self.ride_gear: dict[tuple[str, str], str | None] = {}
        for r in rides:
            gid = r["gear_id"]
            self.ride_gear[(r["athlete_id"], r["activity_id"])] = gid
            known = (r["athlete_id"], gid) in self.by_id
            if not gid or gid.startswith(NOT_BIKES) or known or "Ride" not in (r["sport"] or ""):
                continue
            if r["date"] < as_of - timedelta(days=UNKNOWN_DAYS):
                continue
            u = self.unknown.setdefault(
                (r["athlete_id"], gid),
                UnknownBike(r["athlete_id"], gid, bike_names.get((r["athlete_id"], gid))),
            )
            u.rides += 1
            u.km += r["distance_km"] or 0.0
            u.last_ride = max(u.last_ride or r["date"], r["date"])

    def current(self, athlete_id: str | None = None) -> list[GearItem]:
        """Items in use, most urgent first."""
        out = [
            i
            for i in self.items
            if i.active(self.as_of) and (athlete_id is None or i.athlete_id == athlete_id)
        ]
        return sorted(
            out,
            key=lambda i: (
                STATUS_STYLE[i.status(self.as_of)][1],
                i.athlete_id,
                i.bike or i.name,
                i.component,
                i.name,
            ),
        )

    def attention(self, athlete_id: str) -> tuple[int, int]:
        """(overdue, due soon), for the team table."""
        st = [i.status(self.as_of) for i in self.current(athlete_id)]
        return st.count("overdue"), st.count("due soon")

    def unregistered(self, athlete_id: str | None = None) -> list[UnknownBike]:
        return sorted(
            (u for u in self.unknown.values() if athlete_id in (None, u.athlete_id)),
            key=lambda u: -u.rides,
        )

    def kit(self, athlete_id: str, activity_id: str) -> Kit | None:
        gid = self.ride_gear.get((athlete_id, activity_id))
        if gid is None:
            return None
        bike = self.by_id.get((athlete_id, gid))
        if bike is None:
            u = self.unknown.get((athlete_id, gid))
            return Kit(bike=u.label if u else None)
        parts = [
            i
            for i in self.items
            if i.athlete_id == athlete_id and i.bike == bike.name and i.active(self.as_of)
        ]

        def one(kinds: set[str]) -> str | None:
            names = [p.name for p in parts if p.type in kinds]
            return None if not names else names[0] if len(names) == 1 else "?"

        return Kit(bike=bike.name, wheels=one(WHEELS), tyres=one(TYRES))


# --- database ---------------------------------------------------------------------------


def gear(db: Database, as_of: date) -> Gear | None:
    """None while there is no gear and no ride with a bike: before the first sync."""
    rows = db.query("SELECT * FROM intervals_gear ORDER BY athlete_id, gear_id")
    if not rows and not db.query("SELECT 1 FROM gear_ride WHERE gear_id IS NOT NULL LIMIT 1"):
        return None
    rem: dict[tuple[str, str], list[Reminder]] = {}
    for r in db.query("SELECT * FROM intervals_gear_reminder ORDER BY reminder_id"):
        rem.setdefault((r["athlete_id"], r["gear_id"]), []).append(
            Reminder(
                name=r["name"],
                km=r["km"],
                hours=r["hours"],
                rides=r["rides"],
                days=r["days"],
                km_used=r["km_used"],
                hours_used=r["hours_used"],
                rides_used=r["rides_used"],
                days_used=r["days_used"],
                snoozed_until=r["snoozed_until"],
            )
        )
    parent = {
        (r["athlete_id"], cid): r["name"] or r["gear_id"]
        for r in rows
        for cid in (r["component_ids"] or [])
    }
    items = [
        GearItem(
            athlete_id=r["athlete_id"],
            gear_id=r["gear_id"],
            type=r["type"] or "Equipment",
            name=r["name"] or r["gear_id"],
            component=bool(r["component"]),
            bike=parent.get((r["athlete_id"], r["gear_id"])),
            km=r["km"] or 0.0,
            hours=r["hours"] or 0.0,
            rides=r["rides"] or 0,
            purchased=r["purchased"],
            retired=r["retired"],
            reminders=rem.get((r["athlete_id"], r["gear_id"]), []),
        )
        for r in rows
    ]
    rides = db.query("SELECT * FROM gear_ride WHERE date <= ? ORDER BY date", [as_of])
    bike_names = {
        (r["athlete_id"], r["gear_id"]): r["name"] for r in db.query("SELECT * FROM intervals_bike")
    }
    return Gear(items, rides, bike_names, as_of)
