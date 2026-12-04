"""Season calendar and race readiness, from intervals.icu.

For each A, B and C race: fitness and form on race morning (the day before's
values: race day's own value already includes the race). Upcoming races use
intervals.icu's projection from the planned workouts; past races use what was
measured. Form is checked against a target range per priority (rules.yaml). If
the plan ends too long before the race, the projection only shows the athlete
resting, so the race reads "not planned yet". Context only; the daily status is
never changed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from readiness.config import RaceRules
from readiness.model.load import form_zone
from readiness.storage.db import Database

BACK_DAYS = 365
STALE_DAYS = 2
VERDICTS = ("on track", "too tired", "too fresh", "not planned yet", "no data", "done")


@dataclass
class Race:
    event_id: int
    priority: str  # A | B | C
    date: date
    name: str | None = None
    sport: str | None = None
    description: str | None = None

    @property
    def title(self) -> str:
        return self.name or f"{self.priority} race"


@dataclass
class RaceReadiness:
    race: Race
    days_to_go: int
    fitness: float | None  # race morning
    fatigue: float | None
    projected: bool  # from the plan rather than measured
    planned: bool  # the plan reaches the race
    target: tuple[float, float]

    @property
    def form(self) -> float | None:
        if self.fitness is None or self.fatigue is None:
            return None
        return self.fitness - self.fatigue

    @property
    def form_pct(self) -> float | None:
        if self.form is None or not self.fitness:
            return None
        return 100 * self.form / self.fitness

    @property
    def zone(self) -> str | None:
        return form_zone(self.form_pct)

    @property
    def past(self) -> bool:
        return self.days_to_go < 0

    @property
    def verdict(self) -> str:
        if self.past:
            return "done"
        if self.form_pct is None:
            return "no data"
        if not self.planned:
            return "not planned yet"
        lo, hi = self.target
        if self.form_pct < lo:
            return "too tired"
        if self.form_pct > hi:
            return "too fresh"
        return "on track"


@dataclass
class ProjectionDay:
    date: date
    ctl: float | None
    atl: float | None
    planned_load: float = 0.0
    projected: bool = True


@dataclass
class SeasonView:
    as_of: date
    races: list[RaceReadiness] = field(default_factory=list)  # by date
    days: list[ProjectionDay] = field(default_factory=list)  # measured, then projected
    fetched_on: date | None = None
    plan_end: date | None = None  # last day with a planned workout
    peak_fitness: tuple[date, float] | None = None  # highest measured, last 12 months

    @property
    def upcoming(self) -> list[RaceReadiness]:
        return [r for r in self.races if not r.past]

    @property
    def past(self) -> list[RaceReadiness]:
        return [r for r in self.races if r.past]

    @property
    def next_race(self) -> RaceReadiness | None:
        return next(iter(self.upcoming), None)

    @property
    def next_a_race(self) -> RaceReadiness | None:
        return next((r for r in self.upcoming if r.race.priority == "A"), None)

    @property
    def available(self) -> bool:
        return bool(self.races) or any(d.projected for d in self.days)

    def stale(self) -> bool:
        return self.fetched_on is not None and (self.as_of - self.fetched_on).days > STALE_DAYS


def season(db: Database, athlete_id: str, as_of: date, rules: RaceRules) -> SeasonView:
    view = SeasonView(as_of=as_of)
    measured = {
        r["date"]: r
        for r in db.query(
            "SELECT date, ctl, atl FROM intervals_wellness WHERE athlete_id = ? "
            "AND date BETWEEN ? AND ? AND ctl IS NOT NULL",
            [athlete_id, as_of - timedelta(days=BACK_DAYS + 1), as_of],
        )
    }
    projected = {
        r["date"]: r
        for r in db.query(
            "SELECT * FROM intervals_projection WHERE athlete_id = ? AND date > ? ORDER BY date",
            [athlete_id, as_of],
        )
    }
    fetched = db.query(
        "SELECT max(fetched_on) AS f, max(date) FILTER (WHERE planned_load > 0) AS p "
        "FROM intervals_projection WHERE athlete_id = ?",
        [athlete_id],
    )[0]
    view.fetched_on, view.plan_end = fetched["f"], fetched["p"]
    if measured:
        peak = max(measured.values(), key=lambda r: r["ctl"])
        view.peak_fitness = (peak["date"], peak["ctl"])

    def at(d: date) -> tuple[float | None, float | None, bool]:
        if d <= as_of and d in measured:
            return measured[d]["ctl"], measured[d]["atl"], False
        if d in projected:
            return projected[d]["ctl"], projected[d]["atl"], True
        return None, None, d > as_of

    gap = timedelta(days=rules.plan_gap_days)
    start = view.fetched_on or as_of
    for r in db.query(
        "SELECT * FROM intervals_race WHERE athlete_id = ? AND date BETWEEN ? AND ? "
        "ORDER BY date, priority",
        [athlete_id, as_of - timedelta(days=BACK_DAYS), as_of + timedelta(days=BACK_DAYS)],
    ):
        race = Race(
            r["event_id"], r["priority"], r["date"], r["name"], r["sport"], r["description"]
        )
        ctl, atl, proj = at(race.date - timedelta(days=1))
        planned = race.date - gap <= start or (
            view.plan_end is not None and view.plan_end >= race.date - gap
        )
        view.races.append(
            RaceReadiness(
                race=race,
                days_to_go=(race.date - as_of).days,
                fitness=ctl,
                fatigue=atl,
                projected=proj,
                planned=planned,
                target=rules.form_pct[race.priority],
            )
        )
    for d in sorted(measured):
        if d >= as_of - timedelta(days=42):
            m = measured[d]
            view.days.append(ProjectionDay(d, m["ctl"], m["atl"], projected=False))
    for d, p in projected.items():
        view.days.append(ProjectionDay(d, p["ctl"], p["atl"], p["planned_load"]))
    return view
