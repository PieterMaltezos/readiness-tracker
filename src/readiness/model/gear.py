"""Gear: the team's register (the Gear tab of the shared sheet) and its use on rides.

The register lists bikes, parts fitted to a bike (wheels, tyres, chain, ...) and
other kit (power meters, CORE sensors, lactate meters). A ride counts for a bike
when the ride's bike (from Garmin or Strava, via intervals.icu) has the bike's
name on rides, and for each part fitted to that bike on the day of the ride.

When a bike has one part of a type fitted, every ride counts for it. When it has
several of a type (training and race wheels), the athlete's comment on the ride
picks one by its short name ("60mm"); a ride without such a comment counts for
none of them, and the Check column says how many rides that was. Indoor rides
(trainer, Zwift) do not count for wheels and tyres.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from readiness.config import Athlete
from readiness.storage.db import Database

TEAM = "team"
DUE_SOON = 0.9  # share of a service interval from which an item is "due soon"
NOT_INDOOR = {"wheels", "tyres"}  # off the bike, or not turning, on a trainer
KINDS = {  # normalised type -> words accepted in the Type column
    "bike": {"bike", "fiets", "bicycle"},
    "wheels": {"wheels", "wheel", "wheelset", "wielen", "wiel", "wielset"},
    "tyres": {"tyres", "tyre", "tires", "tire", "banden", "band"},
    "chain": {"chain", "ketting"},
    "cassette": {"cassette"},
}
COLUMNS = {  # register column -> accepted header names (lower case)
    "item": {"item", "name", "naam"},
    "type": {"type"},
    "athlete": {"athlete", "atleet", "renner", "rider"},
    "bike": {"bike", "fiets", "on bike"},
    "ride_name": {"ride name", "name on rides", "naam op ritten"},
    "short_name": {"short name", "korte naam", "comment word"},
    "since": {"since", "sinds", "in use since", "fitted"},
    "until": {"until", "tot", "retired", "removed"},
    "last_service": {"last service", "laatste service", "serviced"},
    "start_km": {"start km", "km at start", "km bij start"},
    "service_km": {"service km", "service every km", "service every (km)"},
    "service_days": {"service days", "service every days", "service every (days)"},
    "serial": {"serial", "serial number", "serienummer"},
    "notes": {"notes", "notities", "opmerkingen"},
}
REQUIRED = ("item", "type", "athlete")
EPOCH = date(1899, 12, 30)


def kind_of(type_text: str) -> str:
    t = type_text.strip().lower()
    return next((k for k, words in KINDS.items() if t in words), t)


@dataclass
class GearItem:
    row_no: int
    athlete: str  # athlete id or TEAM
    item: str
    type: str
    bike: str | None = None
    ride_name: str | None = None
    short_name: str | None = None
    since: date | None = None
    until: date | None = None
    last_service: date | None = None
    start_km: float | None = None
    service_km: float | None = None
    service_days: int | None = None
    serial: str | None = None
    notes: str | None = None

    @property
    def kind(self) -> str:
        return kind_of(self.type)

    @property
    def is_bike(self) -> bool:
        return self.kind == "bike"

    def fitted(self, d: date) -> bool:
        return (self.since is None or self.since <= d) and (self.until is None or d < self.until)

    def retired(self, as_of: date) -> bool:
        return self.until is not None and self.until <= as_of


# --- reading the register ---------------------------------------------------------------


def _date(v) -> date | None:
    """A cell read as UNFORMATTED_VALUE: a date serial, or text typed as a date."""
    if v in (None, ""):
        return None
    if isinstance(v, int | float):
        return EPOCH + timedelta(days=int(v))
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"not a date: {s!r}")


def _num(v) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, int | float):
        return float(v)
    s = str(v).strip().lower().removesuffix("km").removesuffix("days").removesuffix("dagen")
    s = s.strip().replace(" ", "")
    if "," in s or re.fullmatch(r"\d{1,3}(\.\d{3})+", s):  # Dutch: 3.000 or 2,5
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        raise ValueError(f"not a number: {v!r}") from None


def _text(v) -> str | None:
    s = "" if v is None else str(v).strip()
    return s or None


def parse_register(values: list[list], athletes: list[Athlete]) -> tuple[list[GearItem], list[str]]:
    """Rows of the Gear tab (header first) -> items, and problems found in it.
    A row with a problem is left out; the rest still count."""
    if not values:
        return [], ["the Gear tab is empty: it needs a header row"]
    header = [str(h).strip().lower() for h in values[0]]
    where: dict[str, int] = {}
    for key, names in COLUMNS.items():
        for i, h in enumerate(header):
            if h in names:
                where.setdefault(key, i)
    missing = [k for k in REQUIRED if k not in where]
    if missing:
        return [], [f"the Gear tab has no column {', '.join(m.title() for m in missing)}"]
    who = {a.id.lower(): a.id for a in athletes} | {a.display_name.lower(): a.id for a in athletes}
    items, problems, seen = [], [], set()
    for n, row in enumerate(values[1:], start=2):

        def cell(key: str, row=row):
            i = where.get(key)
            return row[i] if i is not None and i < len(row) else None

        if not any(_text(v) for v in row):
            continue
        name, typ, ath = _text(cell("item")), _text(cell("type")), _text(cell("athlete"))
        if not (name and typ and ath):
            problems.append(f"row {n}: Item, Type and Athlete are needed")
            continue
        aid = TEAM if ath.lower() == TEAM else who.get(ath.lower())
        if aid is None:
            problems.append(f"row {n}: athlete {ath!r} is not in athletes.yaml (or 'team')")
            continue
        try:
            it = GearItem(
                row_no=n,
                athlete=aid,
                item=name,
                type=typ,
                bike=_text(cell("bike")),
                ride_name=_text(cell("ride_name")),
                short_name=_text(cell("short_name")),
                since=_date(cell("since")),
                until=_date(cell("until")),
                last_service=_date(cell("last_service")),
                start_km=_num(cell("start_km")),
                service_km=_num(cell("service_km")),
                service_days=None if (d := _num(cell("service_days"))) is None else int(d),
                serial=_text(cell("serial")),
                notes=_text(cell("notes")),
            )
        except ValueError as e:
            problems.append(f"row {n}: {e}")
            continue
        key = (aid, name.lower(), it.since)
        if key in seen:
            problems.append(f"row {n}: {name!r} is listed twice for the same date")
            continue
        seen.add(key)
        items.append(it)
    names = {(i.athlete, i.item.lower()) for i in items if i.is_bike}
    for i in items:
        if i.bike and (i.athlete, i.bike.lower()) not in names:
            problems.append(f"row {i.row_no}: bike {i.bike!r} is not in the register")
    return items, problems


def store_register(db: Database, items: list[GearItem], now: datetime) -> None:
    db.con.execute("DELETE FROM gear_item")
    db.upsert("gear_item", [{**i.__dict__, "read_at": now} for i in items])


def load_register(db: Database) -> list[GearItem]:
    rows = db.query("SELECT * EXCLUDE (read_at) FROM gear_item ORDER BY row_no")
    return [GearItem(**r) for r in rows]


# --- use on rides -----------------------------------------------------------------------


@dataclass
class Ride:
    athlete_id: str
    activity_id: str
    date: date
    indoor: bool
    gear_id: str | None
    distance_km: float
    moving_h: float
    comments: str = ""


@dataclass
class Kit:
    bike: str | None = None  # register name, or the name on the ride if not registered
    parts: dict[str, str] = field(default_factory=dict)  # kind -> item ("?" = unknown)


@dataclass
class UnknownBike:
    """A bike on rides that no bike in the register matches."""

    athlete_id: str
    gear_id: str
    name: str | None
    rides: int = 0
    km: float = 0.0
    last_ride: date | None = None

    @property
    def label(self) -> str:
        return self.name or self.gear_id


@dataclass
class GearUse:
    item: GearItem
    km: float = 0.0  # since fitted, including start km
    hours: float = 0.0
    rides: int = 0
    last_ride: date | None = None
    km_since_service: float = 0.0
    days_since_service: int | None = None
    unassigned: int = 0  # rides on its bike where it could not be told apart
    notes: list[str] = field(default_factory=list)

    @property
    def used(self) -> float | None:
        """Share of the service interval used (the larger of km and days)."""
        shares = []
        if self.item.service_km:
            shares.append(self.km_since_service / self.item.service_km)
        if self.item.service_days and self.days_since_service is not None:
            shares.append(self.days_since_service / self.item.service_days)
        return max(shares) if shares else None

    @property
    def status(self) -> str:
        u = self.used
        if u is None:
            return "no interval"
        return "overdue" if u >= 1 else "due soon" if u >= DUE_SOON else "ok"


STATUS_STYLE = {
    "overdue": ("🔴", 0),
    "due soon": ("🟠", 1),
    "ok": ("🟢", 2),
    "no interval": ("⚪", 3),
}


class Gear:
    """The register matched to the rides, for one as-of date."""

    def __init__(
        self, items: list[GearItem], rides: list[Ride], bike_names: dict, as_of: date
    ) -> None:
        self.items, self.rides, self.as_of = items, rides, as_of
        self.bike_names = bike_names  # (athlete_id, gear_id) -> name on rides
        self.bikes = [i for i in items if i.is_bike]
        self.parts: dict[tuple[str, str], list[GearItem]] = {}
        for i in items:
            if i.bike and not i.is_bike:
                self.parts.setdefault((i.athlete, i.bike.lower()), []).append(i)
        self.uses = {i.row_no: GearUse(i) for i in items}
        self.kits: dict[tuple[str, str], Kit] = {}
        self.unknown_bikes: dict[tuple[str, str], UnknownBike] = {}  # by (athlete, gear id)
        for r in rides:
            self._count(r)
        self._finish()

    def _bike_for(self, r: Ride) -> GearItem | None:
        if not r.gear_id:
            return None
        names = {r.gear_id.lower()}
        if n := self.bike_names.get((r.athlete_id, r.gear_id)):
            names.add(n.lower())
        for b in self.bikes:
            mine = b.athlete == r.athlete_id and b.fitted(r.date)
            if mine and (b.ride_name or b.item).lower() in names:
                return b
        return None

    def _count(self, r: Ride) -> None:
        bike = self._bike_for(r)
        kit = Kit()
        self.kits[(r.athlete_id, r.activity_id)] = kit
        if bike is None:
            if r.gear_id:
                name = self.bike_names.get((r.athlete_id, r.gear_id)) or None
                kit.bike = name
                ub = self.unknown_bikes.setdefault(
                    (r.athlete_id, r.gear_id), UnknownBike(r.athlete_id, r.gear_id, name)
                )
                ub.rides += 1
                ub.km += r.distance_km
                ub.last_ride = max(ub.last_ride or r.date, r.date)
            return
        kit.bike = bike.item
        self._add(bike, r)
        by_kind: dict[str, list[GearItem]] = {}
        for p in self.parts.get((bike.athlete, bike.item.lower()), []):
            if p.fitted(r.date):
                by_kind.setdefault(p.kind, []).append(p)
        words = set(re.findall(r"\w+", r.comments.lower()))
        for kind, ps in by_kind.items():
            if r.indoor and kind in NOT_INDOOR:
                continue
            if len(ps) == 1:
                chosen = ps[0]
            else:
                named = [p for p in ps if p.short_name and _says(r.comments, words, p.short_name)]
                if len(named) != 1:
                    for p in ps:
                        self.uses[p.row_no].unassigned += 1
                    kit.parts[kind] = "?"
                    continue
                chosen = named[0]
            kit.parts[kind] = chosen.item
            self._add(chosen, r)

    def _add(self, item: GearItem, r: Ride) -> None:
        u = self.uses[item.row_no]
        u.km += r.distance_km
        u.hours += r.moving_h
        u.rides += 1
        u.last_ride = max(u.last_ride or r.date, r.date)
        if item.last_service is None or r.date >= item.last_service:
            u.km_since_service += r.distance_km

    def _finish(self) -> None:
        for u in self.uses.values():
            i = u.item
            if i.start_km:
                u.km += i.start_km
                if i.last_service is None:
                    u.km_since_service += i.start_km
            start = i.last_service or i.since
            if start is not None:
                u.days_since_service = (self.as_of - start).days
            if u.unassigned:
                u.notes.append(
                    f"{u.unassigned} rides not counted: several {i.kind} on {i.bike}, "
                    "no short name in the comment"
                )
            if i.is_bike and u.rides == 0 and not i.retired(self.as_of):
                u.notes.append(f"no rides with the bike {(i.ride_name or i.item)!r} yet")
            if i.service_km and i.athlete == TEAM:
                u.notes.append("km are not counted for team items")

    # --- views ---------------------------------------------------------------------------

    def current(self, athlete_id: str | None = None) -> list[GearUse]:
        """Items in use, most urgent first."""
        out = [
            u
            for u in self.uses.values()
            if not u.item.retired(self.as_of)
            and (athlete_id is None or u.item.athlete == athlete_id)
        ]
        return sorted(out, key=lambda u: (STATUS_STYLE[u.status][1], u.item.athlete, u.item.row_no))

    def unregistered(self, since: date | None = None) -> list[UnknownBike]:
        """Bikes on rides (since a date) that are not in the register, most used first.
        Shoes from Strava ("g..." ids) are left out."""
        return sorted(
            (
                u
                for u in self.unknown_bikes.values()
                if not u.gear_id.startswith("g")
                and (since is None or (u.last_ride and u.last_ride >= since))
            ),
            key=lambda u: -u.rides,
        )

    def kit(self, athlete_id: str, activity_id: str) -> Kit | None:
        return self.kits.get((athlete_id, activity_id))

    def attention(self, athlete_id: str) -> tuple[int, int]:
        """(overdue, due soon) for the team table."""
        us = self.current(athlete_id)
        return (
            sum(u.status == "overdue" for u in us),
            sum(u.status == "due soon" for u in us),
        )


def _says(text: str, words: set[str], short: str) -> bool:
    s = short.strip().lower()
    return s in words if re.fullmatch(r"\w+", s) else s in text.lower()


def gear(db: Database, as_of: date) -> Gear | None:
    """The register and rides from the database; None while there is no register."""
    items = load_register(db)
    if not items:
        return None
    rides = [
        Ride(
            r["athlete_id"],
            r["activity_id"],
            r["date"],
            r["indoor"],
            r["gear_id"],
            r["distance_km"] or 0.0,
            r["moving_h"] or 0.0,
            r["comments"] or "",
        )
        for r in db.query(
            "SELECT g.*, (SELECT string_agg(m.content, ' ') FROM intervals_message m "
            "WHERE m.athlete_id = g.athlete_id AND m.activity_id = g.activity_id "
            "AND m.by_athlete) AS comments FROM gear_ride g WHERE g.date <= ? "
            "ORDER BY g.date",
            [as_of],
        )
    ]
    names = {
        (r["athlete_id"], r["gear_id"]): r["name"] for r in db.query("SELECT * FROM intervals_bike")
    }
    return Gear(items, rides, names, as_of)


def oldest_needed(items: list[GearItem], athlete_id: str, today: date) -> date | None:
    """How far back rides are needed for this athlete; None if nothing of theirs
    in the register is used on a bike."""
    mine = [i for i in items if i.athlete == athlete_id and (i.is_bike or i.bike)]
    if not mine:
        return None
    starts = [i.since for i in mine if i.since] + [i.last_service for i in mine if i.last_service]
    return min([*starts, today - timedelta(days=120)])
